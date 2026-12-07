"""A run without project documents: the operator's default project (ADR 0024).

Every test builds a real installation, as ``test_config`` does: the operator's
three documents as files, and checkouts and directories on disk.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from test_accounts import Lookups, _router_user
from test_config import (
    VALID,
    Installation,
    _commit,
    _fixture,
    _git,
    _install,
    _project_files,
    _write,
)

from agent_router import cli
from agent_router.config import (
    BINDINGS_FILE,
    POLICY_FILE,
    PROJECT_FILE,
    REGISTRY_FILE,
    TRUSTED_POLICY_FILE,
    ConfigError,
    Configuration,
    Refused,
    RunConfiguration,
    repository,
    resolve,
)
from agent_router.config import directory as directories
from agent_router.config.repository import (
    GitDirectory,
    git_directory,
    read_definition,
    workspace_root,
)
from agent_router.contracts import (
    ErrorCode,
    Mode,
    Principal,
    ProjectConfig,
    ProjectPolicy,
    RiskLevel,
    Sensitivity,
    TaskRequest,
    TrustedPolicy,
    UseMode,
    effective_policy,
)
from agent_router.contracts.gate import foreign_inputs
from agent_router.contracts.identity import ConfigVersions, Lineage, RunIdentity
from agent_router.contracts.lifecycle import (
    Caller,
    Grant,
    GrantedWorkspace,
    LedgerError,
    ReferenceStore,
)

NOW = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
INTERACTIVE = UseMode.PERSONAL_INTERACTIVE


def _defaulted(base: Path, **grant: Any) -> Installation:
    """An installation whose trusted policy names a default project granted to alice."""
    installation = _install(base, "gateway.yaml", "alice")
    installation.rewrite(
        TRUSTED_POLICY_FILE,
        lambda trusted: trusted.update(
            grants=[
                {"project": "anywhere", "principals": ["alice"], "jira_projects": ["OPS"]} | grant,
                *trusted["grants"],
            ],
            default_project="anywhere",
        ),
    )
    return installation


def _checkout(base: Path, files: dict[str, Any] | None = None) -> Path:
    """A repository no project binds, with one commit."""
    base.mkdir(parents=True)
    _git(base, "init", "-q", "-b", "main")
    _commit(base, files or {"README.md": "nothing of the router\n"}, "start")
    return base


def _notes(base: Path) -> Path:
    """A directory in no repository, of the router's user alone."""
    (base / "sub").mkdir(parents=True)
    base.chmod(0o755)
    (base / "todo.md").write_text("- write the report\n")
    (base / "sub" / "plan.txt").write_text("first draft\n")
    return base


def _request(installation: Installation, cwd: Path, **changes: Any) -> TaskRequest:
    document = json.loads((VALID / "TaskRequest" / "execute-text.json").read_text())
    document.pop("project")
    document["workspace"] = {"cwd": str(cwd)}
    document.update(changes)
    return TaskRequest.parse(document)


def _pin(
    installation: Installation,
    cwd: Path,
    configuration: Configuration | None = None,
    **changes: Any,
) -> RunConfiguration:
    """A request pinned and accepted: a directory's snapshot is kept, as the ledger does."""
    configuration = configuration or installation.configuration()
    run = configuration.pin(installation.principal, _request(installation, cwd, **changes))
    configuration.keep(run)
    return run


def _refused(installation: Installation, cwd: Path, **changes: Any) -> Refused:
    with pytest.raises(Refused) as refused:
        _pin(installation, cwd, **changes)
    return refused.value


def _identity(run: RunConfiguration) -> RunIdentity:
    return RunIdentity(
        contract_version="1",
        run_id="run_" + "d" * 32,
        principal=run.principal,
        project=run.accepted.project,
        documents_of=run.documents_of,
        workspace=run.workspace,
        mode=run.mode,
        config_versions=run.versions,
        request_fingerprint="sha256:" + "0" * 64,
        idempotency_key="key-default",
        lineage=Lineage(root_run_id="run_" + "d" * 32, depth=0),
        created_at=NOW,
    )


# --- who may route outside a project -------------------------------------------------------


def test_without_a_default_project_nothing_outside_a_project_is_routed(tmp_path: Path) -> None:
    installation = _install(tmp_path, "gateway.yaml", "alice")
    checkout = _checkout(tmp_path / "work" / "scratch")
    refused = _refused(installation, checkout)
    assert refused.code is ErrorCode.PROJECT_NOT_AUTHORIZED
    assert PROJECT_FILE in str(refused) and "default project" in str(refused)
    # The bound checkout is routed as before, named or not.
    bound = installation.configuration().pin(installation.principal, installation.request())
    assert (bound.accepted.project, bound.default) == ("infra", False)
    assert _pin(installation, installation.repository).accepted.project == "infra"


def test_a_checkout_no_project_binds_is_the_default_project_s(tmp_path: Path) -> None:
    installation = _defaulted(tmp_path)
    checkout = _checkout(tmp_path / "work" / "scratch")
    (checkout / "deep").mkdir()
    store = installation.store()
    run = _pin(installation, checkout / "deep", Configuration(store))
    trusted = store.current.trusted
    assert run.default and not run.directory and not run.operators
    assert run.accepted.project == "anywhere"
    assert run.workspace.model_dump() == {
        "repository": resolve.DEFAULT_REPOSITORY,
        "root": str(checkout),
        "base_revision": _git(checkout, "rev-parse", "HEAD"),
    }
    assert (run.versions.project_config, run.versions.project_policy) == ("default", "default")
    # The trusted policy as it is: every manufacturer and provider it allows, no model list,
    # its budget and review rule, the grant's context sources, no checks.
    policy = run.accepted
    assert policy.allowed_manufacturers == trusted.allowed_manufacturers
    assert policy.allowed_providers == trusted.allowed_providers
    assert policy.allowed_models is None
    assert (policy.budget, policy.limits) == (trusted.budget, trusted.limits)
    assert policy.review_from == trusted.review_from
    assert policy.jira_projects == ("OPS",) and policy.max_sensitivity == trusted.max_sensitivity
    assert run.definition.config.checks == ()
    assert run.repository == git_directory(str(checkout / ".git"))
    # Nothing of the default goes to the version log: its documents are the trusted policy's.
    for name in (PROJECT_FILE, POLICY_FILE):
        assert store.log.digest_of(f"anywhere:{name}", "default") is None
    # Naming the default selects it too.
    assert _pin(installation, checkout, project="anywhere").default


def test_the_default_review_rule_is_one_named_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installation = _defaulted(tmp_path)
    checkout = _checkout(tmp_path / "work" / "scratch")
    assert _pin(installation, checkout).policy.review_from == "medium"
    monkeypatch.setattr(resolve, "DEFAULT_REVIEW_FROM", RiskLevel.LOW)
    assert _pin(installation, checkout).policy.review_from == "low"


def test_the_default_is_only_for_those_it_is_granted_to(tmp_path: Path) -> None:
    installation = _defaulted(tmp_path)
    checkout = _checkout(tmp_path / "work" / "scratch")
    assert _pin(installation, checkout).default
    installation.rewrite(
        TRUSTED_POLICY_FILE, lambda trusted: trusted["grants"][0].update(principals=["bob"])
    )
    for named in (None, "anywhere"):
        refused = _refused(installation, checkout, project=named)
        assert refused.code is ErrorCode.PROJECT_NOT_AUTHORIZED


def test_the_default_project_is_bound_to_no_workspace(tmp_path: Path) -> None:
    installation = _defaulted(tmp_path)
    installation.rewrite(
        BINDINGS_FILE,
        lambda bindings: bindings["projects"].append(
            {
                "project": "anywhere",
                "workspaces": [{"repository": "x", "path": str(tmp_path / "work" / "x")}],
            }
        ),
    )
    with pytest.raises(ConfigError) as refused:
        installation.store()
    assert any("default_project" in str(problem) for problem in refused.value.problems)


# --- where the default applies --------------------------------------------------------------


def test_a_bound_checkout_is_its_project_s_and_never_the_default_s(tmp_path: Path) -> None:
    installation = _defaulted(tmp_path)
    # Named or not, the bound checkout is its project's.
    assert not _pin(installation, installation.repository).default
    refused = _refused(installation, installation.repository, project="anywhere")
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    assert "name the project" in str(refused)
    # A repository nested in the bound one is not taken out of it by the default.
    nested = _checkout(installation.repository / "vendor" / "lib")
    assert _refused(installation, nested).code is ErrorCode.WORKSPACE_NOT_AUTHORIZED


def _own(project: str = "notes", **policy: Any) -> dict[str, Any]:
    """A checkout's own documents, of a project this installation does not grant."""
    return {
        PROJECT_FILE: {
            "contract_version": "1",
            "project": project,
            "version": "1",
            "repositories": [{"id": "notes", "default_branch": "main"}],
            "context": {"jira_projects": ["OPS"]},
        },
        POLICY_FILE: {"contract_version": "1", "project": project, "version": "1"} | policy,
    }


def test_a_checkout_s_own_documents_narrow_the_default_and_are_recorded(tmp_path: Path) -> None:
    """Rule 1: they narrow the default's grant, never widen it, and their versions are kept."""
    installation = _defaulted(tmp_path)
    checkout = _checkout(tmp_path / "work" / "own", _own(allowed_models=["claude-sonnet"]))
    store = installation.store()
    run = _pin(installation, checkout, Configuration(store))
    assert run.default and run.documents_of == "notes" and run.accepted.project == "anywhere"
    assert run.workspace.repository == "notes"
    assert run.accepted.allowed_models == ("claude-sonnet",)
    # Named by their version and their content, kept apart from any project of the operator's.
    labels = (run.versions.project_config, run.versions.project_policy)
    assert all(label.startswith("1+") and len(label) == 22 for label in labels)
    for name, label in zip((PROJECT_FILE, POLICY_FILE), labels, strict=True):
        assert store.log.digest_of(f"anywhere/notes:{name}", label) is not None
        assert store.log.digest_of(f"notes:{name}", "1") is None
    reasons = {
        one.model: one.reason for one in run.eligibility(Sensitivity.INTERNAL, INTERACTIVE).excluded
    }
    assert reasons["claude-haiku"] == "model"
    # Restored from the commit as recorded, and refreshed by the same rule; a router that
    # did not record the versions does not restore the run.
    restored = Configuration(store).restore(_identity(run), run.repository)
    assert (restored.accepted, restored.documents_of) == (run.accepted, "notes")
    assert installation.configuration().refresh(restored) is not None
    with pytest.raises(Refused, match="accepted under is refused"):
        installation.configuration().restore(_identity(run), run.repository)
    # An identity that does not name the documents' project is not this run's.
    other = _identity(run).model_copy(update={"documents_of": None})
    with pytest.raises(Refused, match="not the ones the run was accepted under"):
        Configuration(store).restore(other, run.repository)
    with pytest.raises(ValueError, match="not of the run this pin was made for"):
        run.check(other)
    # They narrow the modes too.
    plan_only = _checkout(tmp_path / "work" / "plan", _own(allowed_modes=["plan"]))
    assert _refused(installation, plan_only).code is ErrorCode.MODE_NOT_ALLOWED
    # They never widen: a Jira project the default's grant does not have is refused.
    wider = _own()
    wider[PROJECT_FILE]["context"] = {"jira_projects": ["SEC"]}
    refused = _refused(installation, _checkout(tmp_path / "work" / "wider", wider))
    assert refused.code is ErrorCode.INVALID_CONFIGURATION
    # The default's own version names its terms and no repository's.
    reserved = _own(version="default")
    refused = _refused(installation, _checkout(tmp_path / "work" / "reserved", reserved))
    assert refused.code is ErrorCode.INVALID_CONFIGURATION
    # Uncommitted documents are not the checkout's: the commit says nothing.
    plain = _checkout(tmp_path / "work" / "plain")
    _write(plain / PROJECT_FILE, _fixture("ProjectConfig", "infra.yaml"))
    assert _pin(installation, plain).documents_of is None


def test_documents_naming_another_grant_are_that_grant_s_not_the_default_s(
    tmp_path: Path,
) -> None:
    """Rule 2: a project granted here on its own is refused; the default or an unknown one
    is applied under the default's grant."""
    installation = _defaulted(tmp_path)
    granted = _checkout(tmp_path / "work" / "granted", _project_files())
    refused = _refused(installation, granted)
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    assert "bind the checkout to that project" in str(refused)
    named_default = _checkout(tmp_path / "work" / "default", _own("anywhere"))
    run = _pin(installation, named_default)
    assert (run.accepted.project, run.documents_of) == ("anywhere", "anywhere")
    configuration = installation.configuration()
    own = _checkout(tmp_path / "work" / "unknown", _own())
    unknown = _pin(installation, own, configuration)
    assert (unknown.accepted.project, unknown.documents_of) == ("anywhere", "notes")
    assert configuration.refresh(unknown) is not None
    # The hook names the project its documents name: that selects the same run.
    named = _pin(installation, own, configuration, project="notes")
    assert (named.accepted, named.documents_of) == (unknown.accepted, "notes")
    assert _identity(named).selected_by("notes") and not _identity(unknown).selected_by("infra")
    # A project this installation does not know is nothing else: not without documents
    # that name it, and not in a checkout whose documents name another.
    plain = _checkout(tmp_path / "work" / "plain")
    for where, asked in ((plain, "notes"), (own, "elsewhere"), (_notes(tmp_path / "n"), "notes")):
        refused = _refused(installation, where, project=asked)
        assert refused.code is ErrorCode.PROJECT_NOT_AUTHORIZED, (where, asked)
    # A project granted since takes the checkout from the default's runs.
    installation.rewrite(
        TRUSTED_POLICY_FILE,
        lambda trusted: (
            trusted.update(version="40")
            or trusted["grants"].append({"project": "notes", "principals": ["alice"]})
        ),
    )
    configuration._store.reload()
    assert configuration.refresh(unknown) is None
    with pytest.raises(Refused, match="grants on its own"):
        configuration.restore(_identity(unknown), unknown.repository)


def test_two_checkouts_documents_are_two_policies_to_every_guard(tmp_path: Path) -> None:
    """Any checkout may write any version: under the one default grant, the versions a run is
    held to name the content too, for the budget's guard and the gate's."""
    from agent_router.budget.account import BudgetError, governed, open_account

    installation = _defaulted(tmp_path)
    configuration = installation.configuration()
    one = _checkout(tmp_path / "work" / "one", _own(allowed_models=["claude-haiku"]))
    two = _checkout(tmp_path / "work" / "two", _own(allowed_models=["claude-sonnet"]))
    first, second = (_pin(installation, where, configuration) for where in (one, two))
    assert first.accepted.version != second.accepted.version
    identity = _identity(first)
    registry = first.snapshot.registry
    account = open_account(identity, first.accepted, registry, None, NOW)
    governed(account, first.accepted)
    with pytest.raises(BudgetError):
        governed(account, second.accepted)
    with pytest.raises(BudgetError):
        open_account(identity, second.accepted, registry, None, NOW)

    def inputs(run: RunConfiguration) -> Any:
        return cast(
            Any,
            SimpleNamespace(
                identity=identity,
                policy=run.accepted,
                project=run.definition.config,
                registry=registry,
                repository=object(),
            ),
        )

    assert foreign_inputs(inputs(first)) == ()
    assert "project_policy" in foreign_inputs(inputs(second))
    # The same policy beside another configuration (no Jira project of the grant's) is
    # another policy: what it allows is made of both.
    narrower = _own(allowed_models=["claude-haiku"])
    narrower[PROJECT_FILE]["context"] = {"jira_projects": []}
    third = _pin(installation, _checkout(tmp_path / "work" / "three", narrower), configuration)
    assert third.definition.policy_digest == first.definition.policy_digest
    assert third.accepted.version != first.accepted.version
    assert third.versions.project_policy != first.versions.project_policy
    # Each is restored to its own.
    for run in (first, second):
        assert configuration.restore(_identity(run), run.repository).accepted == run.accepted


def test_a_checkout_s_history_binds_no_project_of_the_operator_s(tmp_path: Path) -> None:
    """Versions a checkout's own documents were accepted under are theirs: a project the
    operator binds later under the same name and version is not held to them."""
    installation = _defaulted(tmp_path)
    store = installation.store()
    unbound = _checkout(tmp_path / "work" / "unbound", _own())
    kept = _pin(installation, unbound, Configuration(store))
    labels = (kept.versions.project_config, kept.versions.project_policy)
    for name, label in zip((PROJECT_FILE, POLICY_FILE), labels, strict=True):
        assert store.log.digest_of(f"anywhere/notes:{name}", label) is not None
        assert store.log.digest_of(f"notes:{name}", label) is None
    bound = _checkout(tmp_path / "work" / "bound", _own(allowed_models=["claude-sonnet"]))
    installation.rewrite(
        TRUSTED_POLICY_FILE,
        lambda trusted: (
            trusted.update(version="41")
            or trusted["grants"].append(
                {"project": "notes", "principals": ["alice"], "jira_projects": ["OPS"]}
            )
        ),
    )
    installation.rewrite(
        BINDINGS_FILE,
        lambda bindings: bindings["projects"].append(
            {"project": "notes", "workspaces": [{"repository": "notes", "path": str(bound)}]}
        ),
    )
    store.reload()
    run = _pin(installation, bound, Configuration(store), project="notes")
    assert not run.default and run.accepted.allowed_models == ("claude-sonnet",)


def test_a_name_nobody_has_is_answered_as_one_somebody_else_has(tmp_path: Path) -> None:
    """For a caller whose one grant is the default, a name granted to somebody else and a
    name nobody has get one answer, whatever else is wrong."""
    installation = _defaulted(tmp_path)
    installation.rewrite(
        BINDINGS_FILE,
        lambda bindings: (
            bindings["identities"].append({"principal": "bob", "tenant": "acme"})
            or bindings.update(accounts=[])
        ),
    )
    installation.rewrite(
        TRUSTED_POLICY_FILE, lambda trusted: trusted["grants"][1].update(principals=["bob"])
    )
    broken = _checkout(
        tmp_path / "work" / "broken",
        {PROJECT_FILE: "project: [notes", POLICY_FILE: _own()[POLICY_FILE]},
    )
    plain = _checkout(tmp_path / "work" / "plain")

    def answers(where: Path) -> set[tuple[ErrorCode, str]]:
        found = set()
        for name in ("infra", "nobody"):
            refused = _refused(installation, where, project=name)
            found.add((refused.code, str(refused)))
        return found

    for where in (plain, broken):
        assert len(answers(where)) == 1, where
        assert next(iter(answers(where)))[0] is ErrorCode.PROJECT_NOT_AUTHORIZED
    installation.rewrite(
        TRUSTED_POLICY_FILE, lambda trusted: trusted.update(allowed_modes=["plan"])
    )
    assert len(answers(plain)) == 1
    assert next(iter(answers(plain)))[0] is ErrorCode.PROJECT_NOT_AUTHORIZED


def test_documents_that_cannot_be_read_are_refused_never_passed_over(tmp_path: Path) -> None:
    """Rule 3."""
    installation = _defaulted(tmp_path)
    for name, files in (
        ("policy", {POLICY_FILE: _own()[POLICY_FILE]}),
        ("project", {PROJECT_FILE: _own()[PROJECT_FILE]}),
        ("broken", {PROJECT_FILE: "project: [notes", POLICY_FILE: _own()[POLICY_FILE]}),
        ("apart", _own() | {POLICY_FILE: _own("elsewhere")[POLICY_FILE]}),
    ):
        refused = _refused(installation, _checkout(tmp_path / "work" / name, files))
        assert refused.code is ErrorCode.INVALID_CONFIGURATION, name
    # Something at a document's name that is no file is documents that cannot be read.
    tree = _checkout(tmp_path / "work" / "tree", {f"{PROJECT_FILE}/inside.txt": "notes\n"})
    linked = _checkout(tmp_path / "work" / "linked", {"elsewhere.yaml": "notes\n"})
    (linked / POLICY_FILE).parent.mkdir()
    (linked / POLICY_FILE).symlink_to("../elsewhere.yaml")
    _commit(linked, {}, "a link at the policy's name")
    for where in (tree, linked):
        assert _refused(installation, where).code is ErrorCode.INVALID_CONFIGURATION, where
    # Which of two repositories the checkout is, the request's word does not say: it would
    # choose the checks required of it.
    two = _own()
    two[PROJECT_FILE]["repositories"].append({"id": "other", "default_branch": "main"})
    checkout = _checkout(tmp_path / "work" / "two", two)
    for workspace in ({"cwd": str(checkout)}, {"cwd": str(checkout), "repository": "other"}):
        refused = _refused(installation, checkout, workspace=workspace)
        assert "a binding of the operator's says" in str(refused), workspace


def test_nothing_below_an_operator_s_directory_is_the_default_s(tmp_path: Path) -> None:
    installation = _defaulted(tmp_path)
    tree = tmp_path / "tree"
    tree.mkdir()
    tree.chmod(0o755)
    installation.rewrite(
        BINDINGS_FILE,
        lambda bindings: bindings["projects"][0].update(
            workspaces=[{"repository": "infra-live", "under": str(tree)}]
        ),
    )
    for name, document in _project_files().items():
        _write(tree / name, document)
    # A repository that commits its own documents is no workspace of the directory's
    # project, and not the default's either; nor a directory in no repository below it.
    own = _checkout(tree / "own", _project_files())
    notes = _notes(tree / "notes")
    for where in (own, notes):
        assert _refused(installation, where).code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    # A worktree elsewhere of a repository kept below the directory.
    inside = _checkout(tree / "kept")
    outside = tmp_path / "work" / "linked"
    outside.parent.mkdir(parents=True, exist_ok=True)
    _git(inside, "worktree", "add", "-q", "-b", "side", str(outside))
    refused = _refused(installation, outside)
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    assert "a directory a project is bound by" in str(refused)


def test_nothing_that_holds_what_a_project_is_bound_by_is_the_default_s(tmp_path: Path) -> None:
    """A directory or checkout around a binding would take the operator's files with it."""
    installation = _defaulted(tmp_path)
    outer = _notes(tmp_path / "outer")
    tree = outer / "tree"
    tree.mkdir(mode=0o755)
    for name, document in _project_files().items():
        _write(tree / name, document)
    around = _checkout(tmp_path / "work" / "around")
    bound = around / "bound"
    bound.mkdir()
    installation.rewrite(
        TRUSTED_POLICY_FILE,
        lambda trusted: trusted["grants"].append({"project": "other", "principals": ["alice"]}),
    )
    installation.rewrite(
        BINDINGS_FILE,
        lambda bindings: (
            bindings["projects"][0].update(
                workspaces=[{"repository": "infra-live", "path": str(bound)}]
            )
            or bindings["projects"].append(
                {"project": "other", "workspaces": [{"repository": "x", "under": str(tree)}]}
            )
        ),
    )
    for where in (outer, around):
        refused = _refused(installation, where)
        assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED, where
        assert "holds or lies in a directory a project is bound by" in str(refused)
    beside = _notes(tmp_path / "beside")
    assert _pin(installation, beside).directory


def test_a_worktree_of_a_bound_repository_is_not_the_default_s(tmp_path: Path) -> None:
    """Its commits go to the bound checkout's repository, wherever the worktree lies."""
    installation = _defaulted(tmp_path)
    work = tmp_path / "work"
    # A branch of the bound repository whose commit has no project documents.
    linked = work / "linked"
    _git(installation.repository, "worktree", "add", "-q", "-b", "side", str(linked))
    _git(linked, "rm", "-q", "-r", ".agent-router")
    _git(linked, "commit", "-q", "-m", "without the documents")
    refused = _refused(installation, linked)
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    assert "repository of a workspace bound to a project" in str(refused)
    # A bound checkout that is itself a worktree: its main checkout is not the default's.
    main = _checkout(work / "main")
    bound = work / "bound"
    _git(main, "worktree", "add", "-q", "-b", "bound", str(bound))
    installation.rewrite(
        BINDINGS_FILE,
        lambda bindings: bindings["projects"][0]["workspaces"].append(
            {"repository": "infra-live", "path": str(bound)}
        ),
    )
    refused = _refused(installation, main)
    assert "repository of a workspace bound to a project" in str(refused)


def test_the_router_s_own_directories_are_no_workspace_of_the_default(tmp_path: Path) -> None:
    installation = _defaulted(tmp_path)
    state = installation.state
    state.mkdir(mode=0o700)
    # Inside the state directory, holding the configuration directory or a login home, and
    # the home around all of them.
    inside = _checkout(state / "repo")
    # A directory in no repository, in the state directory or in the configuration's.
    for where in (_notes(state / "notes"), _notes(installation.directory / "notes")):
        refused = _refused(installation, where)
        assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED, where
        assert "router's own directories" in str(refused)
    holding = tmp_path
    _git(holding, "init", "-q", "-b", "main")
    _commit(holding, {"top.txt": "x\n"})
    home = tmp_path / "home"
    _git(home, "init", "-q", "-b", "main")
    _commit(home, {"profile": "x\n"})
    for where in (inside, holding, home):
        refused = _refused(installation, where)
        assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED, where
        assert "router's own directories" in str(refused)
    elsewhere = _checkout(tmp_path / "work" / "fine")
    assert _pin(installation, elsewhere).default


def test_the_router_s_credentials_and_sockets_are_no_workspace_of_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file a credential is read from, as written and as its links resolve, and the
    directory of the router's sockets and the hook's notes. Nothing is read of them."""
    installation = _defaulted(tmp_path)
    keys = _notes(tmp_path / "keys")
    linked = _notes(tmp_path / "linked")
    elsewhere = _notes(tmp_path / "elsewhere")
    (elsewhere / "token").write_text("inert\n")
    (linked / "token").symlink_to(elsewhere / "token")
    shown = _notes(tmp_path / "shown")
    (tmp_path / "mount").symlink_to(shown)

    def bind(bindings: dict[str, Any]) -> None:
        bindings["identities"][0]["credential"] = f"file:{keys / 'submit.token'}"
        bindings["endpoints"][0]["credential"] = f"file:{linked / 'token'}"

    def register(registry: dict[str, Any]) -> None:
        for model in registry["models"]:
            if model["auth"]["credential"].startswith("vault:"):
                model["auth"]["credential"] = f"file:{tmp_path / 'mount' / 'api.key'}"

    installation.rewrite(BINDINGS_FILE, bind)
    installation.rewrite(REGISTRY_FILE, register)
    for where in (keys, linked, elsewhere, shown):
        refused = _refused(installation, where)
        assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED, where
        assert "router's own directories" in str(refused), where
    assert _pin(installation, _notes(tmp_path / "plain")).directory
    # The directory of the sockets and the hook's notes, below the home.
    home = _notes(tmp_path / "person")
    monkeypatch.setenv("HOME", str(home))
    refused = _refused(installation, home)
    assert "router's own directories" in str(refused)
    (home / ".local").mkdir()
    assert "router's own directories" in str(_refused(installation, home / ".local"))


def test_the_program_that_reads_the_router_s_vault_credentials_is_in_no_workspace(
    tmp_path: Path,
) -> None:
    """A run could change the program that reads the router's ``vault:`` credentials, and so
    decide what the router runs to read them: no workspace holds it (ADR 0027)."""
    installation = _defaulted(tmp_path)
    tools = _notes(tmp_path / "tools")
    (tools / "vault-field").write_text("#!/bin/sh\n")
    installation.rewrite(
        BINDINGS_FILE,
        lambda bindings: bindings.update(vault={"program": str(tools / "vault-field")}),
    )
    refused = _refused(installation, tools)
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    assert "router's own directories" in str(refused)
    assert _pin(installation, _notes(tmp_path / "plain")).directory
    # Nor by another name: a hard link to it has no path to compare.
    copies = _notes(tmp_path / "copies")
    os.link(tools / "vault-field", copies / "kept")
    refused = _refused(installation, copies)
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    assert "by another name" in str(refused)


def test_a_credential_is_protected_where_the_kernel_finds_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A path read through a link and back is the file the loader opens, not its text; and a
    snapshot holds no credential file by another name (a hard link), also one put in place
    while the directory is read."""
    installation = _defaulted(tmp_path)
    secrets = _notes(tmp_path / "secrets")
    (secrets / "api.key").write_text("inert\n")
    front = _notes(tmp_path / "front")
    (front / "deep").symlink_to(secrets / "sub")
    spelled = f"file:{front / 'deep' / '..' / 'api.key'}"
    installation.rewrite(
        BINDINGS_FILE, lambda bindings: bindings["endpoints"][0].update(credential=spelled)
    )
    for where in (secrets, front):
        assert "router's own directories" in str(_refused(installation, where)), where
    copies = _notes(tmp_path / "copies")
    os.link(secrets / "api.key", copies / "kept.txt")
    refused = _refused(installation, copies)
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    assert "by another name" in str(refused)
    (copies / "kept.txt").unlink()
    assert _pin(installation, copies).directory
    pinned = directories.pin

    def rotated(path: str, store: Any, guarded: Any, **named: Any) -> str:
        made = pinned(path, store, guarded, **named)
        (secrets / "api.next").write_text("inert\n")
        os.replace(secrets / "api.next", secrets / "api.key")
        return made

    monkeypatch.setattr(directories, "pin", rotated)
    refused = _refused(installation, copies)
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    assert "changed while the directory was read" in str(refused)


def test_the_router_s_files_in_the_system_are_hidden_from_every_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every sandbox shows its child the machine's system: what of the router's own lies
    there, the configuration says, and the supervisor's sandboxes hide it."""
    from agent_router.ledger.supervise import adapters
    from agent_router.runtime import sandbox as boxes
    from agent_router.runtime.sandbox import Sandbox

    installation = _defaulted(tmp_path)
    system = tmp_path / "etc"
    system.mkdir()
    (system / "router.token").write_text("inert\n")
    monkeypatch.setattr(boxes, "exposed", lambda: (system,))
    installation.rewrite(
        BINDINGS_FILE,
        lambda bindings: bindings["endpoints"][0].update(
            credential=f"file:{system / 'router.token'}"
        ),
    )
    hidden = installation.configuration().hidden()
    assert system / "router.token" in hidden
    sandbox = Sandbox(hidden=installation.configuration().hidden)
    assert adapters(sandbox)["claude-code"]()._sandbox is sandbox  # type: ignore[attr-defined]
    after = sandbox.masks()[1]
    assert after[after.index(str(system / "router.token")) - 2 :][:2] == ["--ro-bind", "/dev/null"]


def test_the_router_s_files_in_a_place_a_child_is_shown_are_hidden_wherever_it_lies(
    tmp_path: Path,
) -> None:
    """A place a child is shown outside the system (a Python installation the relay needs,
    ADR 0026) is no way to a file of the router's that lies in it: it is masked there too."""
    from agent_router.runtime.sandbox import Place, Sandbox

    installation = _defaulted(tmp_path)
    python = (tmp_path / "python").resolve()
    (python / "lib").mkdir(parents=True)
    (python / "router.token").write_text("inert\n")
    installation.rewrite(
        BINDINGS_FILE,
        lambda bindings: bindings["endpoints"][0].update(
            credential=f"file:{python / 'router.token'}"
        ),
    )
    hidden = installation.configuration().hidden()
    assert python / "router.token" in hidden
    given = Sandbox(hidden=installation.configuration().hidden).arguments([Place(python)], tmp_path)
    bound = given.index(str(python))
    masked = given.index(str(python / "router.token"))
    assert bound < masked and given[masked - 2 : masked] == ["--ro-bind", "/dev/null"]


def test_the_default_names_no_other_repository(tmp_path: Path) -> None:
    installation = _defaulted(tmp_path)
    checkout = _checkout(tmp_path / "work" / "scratch")
    refused = _refused(installation, checkout, workspace={"cwd": str(checkout), "repository": "x"})
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    named = {"cwd": str(checkout), "repository": resolve.DEFAULT_REPOSITORY}
    assert _pin(installation, checkout, workspace=named).default


def test_more_than_one_project_binding_a_checkout_is_a_question_for_the_person(
    tmp_path: Path,
) -> None:
    installation = _defaulted(tmp_path)
    installation.rewrite(
        TRUSTED_POLICY_FILE,
        lambda trusted: trusted["grants"].append({"project": "other", "principals": ["alice"]}),
    )
    installation.rewrite(
        BINDINGS_FILE,
        lambda bindings: bindings["projects"].append(
            {
                "project": "other",
                "workspaces": [{"repository": "infra-live", "path": str(installation.repository)}],
            }
        ),
    )
    refused = _refused(installation, installation.repository)
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED and "name the project" in str(refused)


# --- a directory in no repository -----------------------------------------------------------


def test_a_directory_in_no_repository_is_pinned_as_a_commit_of_the_router_s_own(
    tmp_path: Path,
) -> None:
    installation = _defaulted(tmp_path)
    notes = _notes(tmp_path / "notes")
    before = sorted(str(p.relative_to(notes)) for p in notes.rglob("*"))
    run = _pin(installation, notes)
    assert run.default and run.directory and run.one_step
    store = os.path.realpath(directories.store_of(str(installation.state)))
    assert run.repository == git_directory(store)
    assert run.workspace.root == str(notes) and run.workspace.repository == "workspace"
    commit = run.workspace.base_revision
    listed = _git(Path(store), "ls-tree", "-r", "--name-only", commit).splitlines()
    assert listed == ["sub/plan.txt", "todo.md"]
    assert _git(Path(store), "rev-parse", f"refs/directories/{commit}") == commit
    assert _git(Path(store), "for-each-ref", "--format=%(refname)").splitlines() == [
        f"refs/directories/{commit}"
    ]
    # A repository inside it is a workspace of its own: nothing of it is taken.
    _checkout(notes / "nested")
    nested = _pin(installation, notes).workspace.base_revision
    assert nested == commit
    (notes / "nested").rename(tmp_path / "nested")
    # Nothing of the directory was written, and the same content is the same commit.
    assert sorted(str(p.relative_to(notes)) for p in notes.rglob("*")) == before
    assert _pin(installation, notes).workspace.base_revision == commit
    (notes / "todo.md").write_text("- send the report\n")
    assert _pin(installation, notes).workspace.base_revision != commit
    # A directory in no repository has no top level: the workspace is the directory named.
    below = _pin(installation, notes / "sub")
    assert below.workspace.root == str(notes / "sub")
    listed = _git(Path(store), "ls-tree", "-r", "--name-only", below.workspace.base_revision)
    assert listed.splitlines() == ["plan.txt"]


def test_showing_a_directory_s_run_writes_nothing_of_the_state(tmp_path: Path) -> None:
    installation = _defaulted(tmp_path)
    notes = _notes(tmp_path / "notes")
    configuration = installation.configuration()
    run = configuration.authorize(
        installation.principal, project=None, mode=Mode.PLAN, cwd=str(notes), record=False
    )
    assert run.directory and not installation.state.exists()
    recorded = configuration.authorize(
        installation.principal, project=None, mode=Mode.PLAN, cwd=str(notes)
    )
    assert recorded.workspace.base_revision == run.workspace.base_revision


def test_a_directory_larger_than_a_run_is_given_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installation = _defaulted(tmp_path)
    notes = _notes(tmp_path / "notes")
    listed = directories._listed

    def unasked(*given: Any) -> list[bytes]:
        raise AssertionError("git listed a directory already too large")

    monkeypatch.setattr(directories, "_listed", unasked)
    monkeypatch.setattr(directories, "MAX_FILES", 2)
    refused = _refused(installation, notes)
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED and "more than 2" in str(refused)
    monkeypatch.setattr(directories, "MAX_FILES", 100)
    monkeypatch.setattr(directories, "MAX_BYTES", 10)
    assert "MiB" in str(_refused(installation, notes))
    monkeypatch.setattr(directories, "_listed", listed)
    monkeypatch.setattr(directories, "MAX_BYTES", 1000)
    assert _pin(installation, notes).directory


def test_a_directory_git_does_not_answer_for_is_not_taken_for_one_in_no_repository(
    tmp_path: Path,
) -> None:
    installation = _defaulted(tmp_path)
    notes = _notes(tmp_path / "notes")
    # A .git that git cannot use: toplevel() has no answer, and that is no showing.
    (notes / ".git").write_text("not a git directory\n")
    refused = _refused(installation, notes / "sub")
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    assert "lies in a repository" in str(refused)
    # A directory others may write to is no workspace of the default either.
    (notes / ".git").unlink()
    notes.chmod(0o757)
    assert "writable by others" in str(_refused(installation, notes))
    notes.chmod(0o755)
    assert _pin(installation, notes).directory


def test_a_directory_only_the_person_s_own_group_may_write_to_is_a_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every directory from the person's documents down made with umask 002 (TCD-96)."""
    installation = _defaulted(tmp_path)
    documents = tmp_path / "Documents"
    notes = _notes(documents / "Dev" / "notes")
    for directory in (documents, documents / "Dev", notes):
        directory.chmod(0o775)
    if os.geteuid() == 0:
        # Root's directories keep root's rule, whoever is in their group. The rest is
        # walked as a stand-in user they are given to.
        with monkeypatch.context() as patched:
            lookups = Lookups(patched, tmp_path, [], [("root", 0, [])])
            installation.rewrite(
                BINDINGS_FILE, lambda bindings: bindings.update(private_groups=True)
            )
            refused = _refused(installation, notes)
            assert "a directory of root's on the way is writable by its group" in str(refused)
            assert lookups.reads == 0
        installation.rewrite(BINDINGS_FILE, lambda bindings: bindings.pop("private_groups"))
    me = _router_user(monkeypatch, documents, documents / "Dev", notes)
    mine = notes.stat().st_gid
    lookups = Lookups(monkeypatch, tmp_path, [("me", me, mine)], [("me", mine, [])])
    # Not without the operator's word that the machine's account files answer for who writes.
    refused = _refused(installation, notes)
    assert str(refused).endswith("a directory on the way is writable by its group")
    assert lookups.reads == 0
    installation.rewrite(BINDINGS_FILE, lambda bindings: bindings.update(private_groups=True))
    run = _pin(installation, notes)
    assert run.directory and run.workspace.root == str(notes)
    # The accounts are read once by each walk: the admission's and the pin's.
    assert lookups.reads == 2
    lookups.users.append(("other", me + 1, mine))
    refused = _refused(installation, notes)
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    assert "writable by its group, and another account is in the group" in str(refused)
    lookups.users.pop()
    lookups.file.write_text("passwd: files sss\ngroup: files sss\n")
    assert "served by 'sss' too" in str(_refused(installation, notes))


def test_a_directory_that_grows_while_it_is_read_is_held_to_the_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bounds hold for what is read and kept, not for an earlier look at the directory."""
    installation = _defaulted(tmp_path)
    notes = _notes(tmp_path / "notes")
    measured = directories._measured
    monkeypatch.setattr(directories, "MAX_BYTES", 1000)
    monkeypatch.setattr(directories, "MAX_FILES", 10)
    store = Path(directories.store_of(str(installation.state)))

    def grown(handle: int) -> list[bytes]:
        found = measured(handle)
        (notes / "todo.md").write_text("x" * 2000)
        return found

    monkeypatch.setattr(directories, "_measured", grown)
    assert "MiB" in str(_refused(installation, notes))

    def more(handle: int) -> list[bytes]:
        found = measured(handle)
        for number in range(12):
            (notes / f"new-{number}.txt").write_text("x\n")
        return found

    (notes / "todo.md").write_text("- write the report\n")
    monkeypatch.setattr(directories, "_measured", more)
    assert "more than 10" in str(_refused(installation, notes))
    assert _git(store, "for-each-ref").strip() == ""
    # Within the bounds, what is kept is what was read.
    for number in range(12):
        (notes / f"new-{number}.txt").unlink()

    def changed(handle: int) -> list[bytes]:
        found = measured(handle)
        (notes / "todo.md").write_text("- read later\n")
        return found

    monkeypatch.setattr(directories, "_measured", changed)
    run = _pin(installation, notes)
    kept = _git(store, "show", f"{run.workspace.base_revision}:todo.md")
    assert kept == "- read later"


def test_a_preview_does_not_read_its_own_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installation = _defaulted(tmp_path)
    notes = _notes(tmp_path / "notes")
    monkeypatch.setattr(tempfile, "tempdir", str(notes))
    configuration = installation.configuration()
    shown = [
        configuration.authorize(
            installation.principal, project=None, mode=Mode.PLAN, cwd=str(notes), record=False
        ).workspace.base_revision
        for _ in range(2)
    ]
    real = _pin(installation, notes, configuration).workspace.base_revision
    assert shown == [real, real]
    # At the bound, and beside another preview's store held open in the directory: no store
    # is counted or read, so the preview is the run's.
    monkeypatch.setattr(directories, "MAX_FILES", 3)
    with directories.scratch_store():
        beside = configuration.authorize(
            installation.principal, project=None, mode=Mode.PLAN, cwd=str(notes), record=False
        )
    assert beside.workspace.base_revision == real


def test_a_snapshot_leaves_out_every_nested_repository(tmp_path: Path) -> None:
    """A bare repository or a checkout below the directory, by whatever name, is no file of
    it; and the git directory a bound checkout keeps elsewhere is in no workspace of the
    default."""
    installation = _defaulted(tmp_path)
    notes = _notes(tmp_path / "notes")
    plain = _pin(installation, notes).workspace.base_revision
    subprocess.run(["git", "init", "-q", "--bare", str(notes / "sub" / "backup")], check=True)
    _checkout(notes / "sub" / "clone")
    # A linked worktree's git directory: a HEAD and where its objects and refs are.
    (notes / "sub" / "linked").mkdir()
    (notes / "sub" / "linked" / "HEAD").write_text("ref: refs/heads/side\n")
    (notes / "sub" / "linked" / "commondir").write_text("../..\n")
    assert _pin(installation, notes).workspace.base_revision == plain
    main = _checkout(tmp_path / "main")
    _git(main, "worktree", "add", "-q", "-b", "side", str(tmp_path / "side"))
    admin = os.open(main / ".git" / "worktrees" / "side", os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert repository.is_repository(admin)
    finally:
        os.close(admin)
    # A bound checkout whose repository lies apart from its work tree.
    storage = _notes(tmp_path / "storage")
    bound = tmp_path / "work" / "bound"
    bound.parent.mkdir(parents=True, exist_ok=True)
    kept = f"--separate-git-dir={storage / 'bound.git'}"
    subprocess.run(["git", "init", "-q", "-b", "main", kept, str(bound)], check=True)
    _commit(bound, {"README.md": "bound\n"}, "start")
    installation.rewrite(
        BINDINGS_FILE,
        lambda bindings: bindings["projects"][0]["workspaces"].append(
            {"repository": "infra-live", "path": str(bound)}
        ),
    )
    refused = _refused(installation, storage)
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    assert "the repository of a workspace bound to a project" in str(refused)


def test_a_repository_made_while_the_directory_is_read_is_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A directory that becomes a repository after git listed it is left out as one that was
    already: each name is read through directories that are none."""
    installation = _defaulted(tmp_path)
    notes = _notes(tmp_path / "notes")
    listed = directories._listed

    def made(handle: int, git_dir: str, index: str, *rest: Any) -> list[bytes]:
        names = listed(handle, git_dir, index, *rest)
        assert b"sub/plan.txt" in names
        subprocess.run(["git", "init", "-q", "--bare", str(notes / "sub")], check=True)
        return names

    monkeypatch.setattr(directories, "_listed", made)
    run = _pin(installation, notes)
    store = Path(directories.store_of(str(installation.state)))
    tree = _git(store, "ls-tree", "-r", "--name-only", run.workspace.base_revision)
    assert tree.splitlines() == ["todo.md"]
    # One made after the first look and before git lists: git lists what it holds, and
    # none of it is counted as a name of the directory.
    shutil.rmtree(notes / "sub")
    (notes / "sub").mkdir()
    (notes / "sub" / "plan.txt").write_text("first draft\n")
    monkeypatch.setattr(directories, "_listed", listed)
    monkeypatch.setattr(directories, "MAX_FILES", 3)
    measured = directories._measured

    def late(handle: int) -> list[bytes]:
        found = measured(handle)
        subprocess.run(["git", "init", "-q", "--bare", str(notes / "late")], check=True)
        return found

    monkeypatch.setattr(directories, "_measured", late)
    run = _pin(installation, notes)
    tree = _git(store, "ls-tree", "-r", "--name-only", run.workspace.base_revision)
    assert tree.splitlines() == ["sub/plan.txt", "todo.md"]


def test_what_lies_in_a_nested_repository_counts_for_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git is told to leave out the nested repositories the first look found, whatever their
    names: what they hold is not listed, so it is neither counted against the bounds nor,
    unreadable, a refusal."""
    installation = _defaulted(tmp_path)
    notes = tmp_path / "notes"
    notes.mkdir()
    notes.chmod(0o755)
    (notes / "note.md").write_text("x\n")
    odd = notes / "odd [x]*?"
    subprocess.run(["git", "init", "-q", "--bare", str(odd)], check=True)
    loose = odd / "objects" / "aa"
    loose.mkdir(parents=True, exist_ok=True)
    for number in range(200):
        (loose / f"{number:038x}").write_text("")
    monkeypatch.setattr(directories, "MAX_FILES", 1)
    run = _pin(installation, notes)
    store = Path(directories.store_of(str(installation.state)))
    tree = _git(store, "ls-tree", "-r", "--name-only", run.workspace.base_revision)
    assert tree.splitlines() == ["note.md"]
    if os.geteuid() == 0:
        return  # root reads a directory of mode 000
    loose.chmod(0)
    try:
        assert _pin(installation, notes).workspace.base_revision == run.workspace.base_revision
    finally:
        loose.chmod(0o755)


def test_git_s_list_is_counted_with_its_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What git lists is held to the bound as it comes: directories made since the first look
    count as names, as they do there."""
    installation = _defaulted(tmp_path)
    notes = _notes(tmp_path / "notes")  # todo.md, sub and sub/plan.txt: three names
    monkeypatch.setattr(directories, "MAX_FILES", 3)
    measured = directories._measured

    def grown(handle: int) -> list[bytes]:
        found = measured(handle)
        (notes / "late").mkdir()
        (notes / "late" / "leaf.txt").write_text("x\n")
        (notes / "todo.md").unlink()
        return found

    monkeypatch.setattr(directories, "_measured", grown)
    refused = _refused(installation, notes)
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED and "more than 3" in str(refused)


def test_a_directory_git_cannot_read_is_no_snapshot(tmp_path: Path) -> None:
    """A directory left out by an error is refused; one the person's ignore rules leave out
    stays out."""
    if os.geteuid() == 0:
        pytest.skip("root reads every directory")
    installation = _defaulted(tmp_path)
    notes = _notes(tmp_path / "notes")
    (notes / "sub").chmod(0)
    try:
        refused = _refused(installation, notes)
        assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
        assert "cannot be read" in str(refused)
        (notes / ".gitignore").write_text("sub/\n")
        run = _pin(installation, notes)
    finally:
        (notes / "sub").chmod(0o755)
    store = Path(directories.store_of(str(installation.state)))
    listed = _git(store, "ls-tree", "-r", "--name-only", run.workspace.base_revision)
    assert listed.splitlines() == [".gitignore", "todo.md"]


def test_a_store_put_in_place_of_the_pinned_one_keeps_nothing(tmp_path: Path) -> None:
    """The snapshot is kept in the store the run is recorded with, or the run is not made."""
    installation = _defaulted(tmp_path)
    notes = _notes(tmp_path / "notes")
    configuration = installation.configuration()
    run = configuration.pin(installation.principal, _request(installation, notes))
    store = Path(directories.store_of(str(installation.state)))
    aside = installation.state / "aside"
    store.rename(aside)
    shutil.copytree(aside, store, symlinks=True)
    with pytest.raises(Refused, match="not the one it was found as"):
        configuration.keep(run)
    for place in (store, aside):
        assert _git(place, "for-each-ref").strip() == "", place


def test_a_store_made_by_many_at_once_is_one_store(tmp_path: Path) -> None:
    state = tmp_path / "state"
    barrier = threading.Barrier(4)
    found: list[Any] = []

    def make() -> None:
        barrier.wait()
        try:
            found.append(directories.open_store(str(state), make=True))
        except directories.DirectoryError as why:
            found.append(why)

    threads = [threading.Thread(target=make) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len({str(one) for one in found}) == 1 and isinstance(found[0], GitDirectory)
    assert [p.name for p in state.iterdir()] == [directories.STORE]


def test_a_store_that_cannot_be_made_is_a_refusal(tmp_path: Path) -> None:
    installation = _defaulted(tmp_path)
    notes = _notes(tmp_path / "notes")
    # A file where the state directory is: nobody makes a store in it, root neither.
    installation.state.write_text("")
    refused = _refused(installation, notes)
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    assert "cannot be made" in str(refused)
    installation.state.unlink()
    if os.geteuid() == 0:
        return  # root writes in a directory of mode 500: the case above stands for it
    installation.state.mkdir(mode=0o500)
    try:
        refused = _refused(installation, notes)
    finally:
        installation.state.chmod(0o700)
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    assert "cannot be made" in str(refused)


def test_a_link_to_a_directory_pins_the_directory_it_leads_to(tmp_path: Path) -> None:
    installation = _defaulted(tmp_path)
    notes = _notes(tmp_path / "notes")
    (tmp_path / "shortcut").symlink_to(notes)
    run = _pin(installation, tmp_path / "shortcut")
    assert run.workspace.root == str(notes)
    assert workspace_root(str(tmp_path / "shortcut")) == str(notes)


# --- restored and refreshed by the same rule --------------------------------------------------


def _restored(installation: Installation, run: RunConfiguration) -> RunConfiguration:
    return installation.configuration().restore(_identity(run), run.repository)


def test_a_default_run_is_restored_and_refreshed_by_the_rule_it_was_pinned_by(
    tmp_path: Path,
) -> None:
    installation = _defaulted(tmp_path)
    checkout = _checkout(tmp_path / "work" / "scratch")
    notes = _notes(tmp_path / "notes")
    for where in (checkout, notes):
        run = _pin(installation, where)
        restored = _restored(installation, run)
        assert restored.versions == run.versions and restored.accepted == run.accepted
        assert (restored.default, restored.directory) == (True, where == notes)
        refreshed = installation.configuration().refresh(restored)
        assert refreshed is not None and refreshed.default
        with pytest.raises(Refused, match="none was kept"):
            installation.configuration().restore(_identity(run), None)
        other = GitDirectory(str(tmp_path), 1, 2)
        with pytest.raises(Refused, match="not the one it was accepted for"):
            installation.configuration().restore(_identity(run), other)


def test_a_default_run_stops_when_the_operator_takes_the_default_away(tmp_path: Path) -> None:
    installation = _defaulted(tmp_path)
    checkout = _checkout(tmp_path / "work" / "scratch")
    configuration = installation.configuration()
    run = configuration.pin(installation.principal, _request(installation, checkout))
    assert configuration.refresh(run) is not None
    installation.rewrite(
        TRUSTED_POLICY_FILE,
        lambda trusted: trusted.update(version="38", default_project=None),
    )
    configuration._store.reload()
    assert configuration.refresh(run) is None
    installation.rewrite(
        TRUSTED_POLICY_FILE,
        lambda trusted: (
            trusted.update(version="39", default_project="anywhere")
            or trusted["grants"][0].update(principals=["bob"])
        ),
    )
    configuration._store.reload()
    assert configuration.refresh(run) is None


def test_a_default_run_stops_when_its_workspace_is_no_longer_the_default_s(
    tmp_path: Path,
) -> None:
    installation = _defaulted(tmp_path)
    checkout = _checkout(tmp_path / "work" / "scratch")
    notes = _notes(tmp_path / "notes")
    configuration = installation.configuration()
    on_checkout = configuration.pin(installation.principal, _request(installation, checkout))
    in_notes = _pin(installation, notes, configuration)
    # The operator binds the checkout to a project; the directory's snapshot is lost.
    installation.rewrite(
        BINDINGS_FILE,
        lambda bindings: bindings["projects"][0]["workspaces"].append(
            {"repository": "infra-live", "path": str(checkout)}
        ),
    )
    configuration._store.reload()
    assert configuration.refresh(on_checkout) is None
    with pytest.raises(Refused, match="no longer the default project's"):
        configuration.restore(_identity(on_checkout), on_checkout.repository)
    store = directories.store_of(str(installation.state))
    _git(Path(store), "update-ref", "-d", f"refs/directories/{in_notes.workspace.base_revision}")
    assert configuration.refresh(in_notes) is None
    with pytest.raises(Refused, match="snapshot is no longer kept"):
        configuration.restore(_identity(in_notes), in_notes.repository)


def test_a_directory_that_became_a_repository_is_not_the_directory_it_was(
    tmp_path: Path,
) -> None:
    installation = _defaulted(tmp_path)
    notes = _notes(tmp_path / "notes")
    configuration = installation.configuration()
    run = _pin(installation, notes, configuration)
    assert configuration.refresh(run) is not None
    _git(notes, "init", "-q", "-b", "main")
    _commit(notes, {"x.txt": "x\n"})
    assert configuration.refresh(run) is None
    with pytest.raises(Refused, match="no longer the default project's"):
        configuration.restore(_identity(run), run.repository)


def test_a_run_of_a_project_does_not_become_the_default_s(tmp_path: Path) -> None:
    """A run accepted under a project's documents is restored under them, never as default."""
    installation = _defaulted(tmp_path)
    run = installation.configuration().pin(installation.principal, installation.request())
    identity = _identity(run).model_copy(
        update={
            "config_versions": run.versions.model_copy(
                update={"project_config": "default", "project_policy": "default"}
            )
        }
    )
    with pytest.raises(Refused):
        installation.configuration().restore(identity, run.repository)


def test_a_default_run_is_restored_only_under_the_terms_it_was_accepted_under(
    tmp_path: Path,
) -> None:
    installation = _defaulted(tmp_path)
    checkout = _checkout(tmp_path / "work" / "scratch")
    (checkout / "sub").mkdir()
    run = _pin(installation, checkout)
    configuration = installation.configuration()
    # Versions of a project's documents are not the default's.
    versions = run.versions.model_copy(update={"project_config": "1", "project_policy": "1"})
    identity = _identity(run).model_copy(update={"config_versions": versions})
    with pytest.raises(Refused, match="not the one the run was accepted under") as refused:
        configuration.restore(identity, run.repository)
    assert refused.value.code is ErrorCode.INVALID_CONFIGURATION
    # A root that is not the checkout's top level is not the workspace that was pinned.
    below = run.workspace.model_copy(update={"root": str(checkout / "sub")})
    identity = _identity(run).model_copy(update={"workspace": below})
    with pytest.raises(Refused, match="not the one the run was accepted for"):
        configuration.restore(identity, run.repository)


def test_a_default_run_stops_when_the_router_s_directories_cannot_be_told(
    tmp_path: Path,
) -> None:
    installation = _defaulted(tmp_path)
    checkout = _checkout(tmp_path / "work" / "scratch")
    configuration = installation.configuration()
    run = configuration.pin(installation.principal, _request(installation, checkout))
    assert configuration.refresh(run) is not None
    # The state directory is a link that leads nowhere yet: where it is, is unknown.
    installation.state.symlink_to(tmp_path / "not-yet")
    refused = _refused(installation, checkout)
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    assert "cannot be resolved" in str(refused)
    assert configuration.refresh(run) is None


def test_a_directory_found_in_a_repository_since_is_not_the_run_s_any_more(
    tmp_path: Path,
) -> None:
    installation = _defaulted(tmp_path)
    notes = _notes(tmp_path / "space" / "notes")
    (tmp_path / "space").chmod(0o755)
    configuration = installation.configuration()
    run = _pin(installation, notes, configuration)
    assert configuration.refresh(run) is not None
    # A .git above that git cannot use: git says nothing, and that is no showing.
    (tmp_path / "space" / ".git").write_text("not a git directory\n")
    assert configuration.refresh(run) is None
    with pytest.raises(Refused, match="no longer the default project's"):
        configuration.restore(_identity(run), run.repository)


# --- what a project's documents narrow ------------------------------------------------------


def test_a_project_s_allowed_models_narrow_and_add_nothing(tmp_path: Path) -> None:
    installation = _install(tmp_path, "gateway.yaml", "alice")
    trusted = installation.store().current.trusted
    config = _fixture("ProjectConfig", "infra.yaml")
    policy = ProjectPolicy.parse(_fixture("ProjectPolicy", "infra-models.yaml"))
    effective = effective_policy(trusted, policy, ProjectConfig.parse(config))
    assert effective.allowed_models == ("claude-sonnet", "gpt-codex")
    _commit(
        installation.repository,
        {
            POLICY_FILE: _fixture("ProjectPolicy", "infra-models.yaml")
            | {"version": "2", "allowed_models": ["claude-sonnet", "no-such-model"]}
        },
    )
    run = installation.configuration().pin(installation.principal, installation.request())
    eligibility = run.eligibility(Sensitivity.INTERNAL, INTERACTIVE)
    assert "claude-sonnet" in eligibility.eligible_models
    reasons = {one.model: one.reason for one in eligibility.excluded}
    assert reasons["claude-haiku"] == "model" and reasons["gpt-codex"] == "model"
    assert run.exclusion("claude-haiku", Sensitivity.INTERNAL, INTERACTIVE) == "model"
    # A restriction of the trusted policy since keeps the project's list.
    assert run.accepted.allowed_models == ("claude-sonnet", "no-such-model")


def test_the_fields_added_change_no_digest_of_a_record_without_them(tmp_path: Path) -> None:
    """Receipts, decisions and logged versions made before the upgrade keep their digests."""
    installation = _install(tmp_path, "gateway.yaml", "alice")
    run = installation.configuration().pin(installation.principal, installation.request())
    identity = _identity(run)
    for record, field in (
        (identity, "documents_of"),
        (run.accepted, "allowed_models"),
        (run.definition.policy, "allowed_models"),
        (run.snapshot.trusted, "default_project"),
    ):
        assert getattr(record, field) is None
        assert field not in json.loads(record.canonical_json()), field
    named = identity.model_copy(update={"documents_of": "notes"})
    assert json.loads(named.canonical_json())["documents_of"] == "notes"
    assert RunIdentity.parse(identity.canonical_json()) == identity


def test_a_default_project_names_one_of_the_grants() -> None:
    document = _fixture("TrustedPolicy", "acme-with-default.yaml")
    assert TrustedPolicy.parse(document).default_project == "anywhere"
    with pytest.raises(ValueError, match="names no grant"):
        TrustedPolicy.parse(document | {"default_project": "nowhere"})


# --- the request, the ledger and the command line --------------------------------------------


def test_a_request_without_a_project_selects_the_one_grant_of_its_pin() -> None:
    request = TaskRequest.parse(
        json.loads((VALID / "TaskRequest" / "execute-text-no-project.json").read_text())
    )
    assert request.project is None
    principal = Caller(principal=Principal(id="alice", tenant="acme", auth="local_process"))
    workspace = GrantedWorkspace(
        repository="workspace", root="/srv/notes/2026", base_revision="a" * 40
    )
    one = Grant(project="anywhere", modes=frozenset({Mode.EXECUTE}), workspaces=(workspace,))
    two = Grant(project="infra", modes=frozenset({Mode.EXECUTE}), workspaces=(workspace,))
    versions = ConfigVersions(
        router="0", registry="1", trusted_policy="1", project_config="d", project_policy="d"
    )

    def resolver(cwd: str) -> str:
        return cwd

    week = timedelta(days=7)
    ledger = ReferenceStore({("acme", "alice"): (one,)}, versions, resolver, week).open()
    answer = ledger.submit(principal, request, NOW)
    identity = ledger._state.runs[answer.run_id].identity
    assert identity.project == "anywhere" and identity.selected_by(None)
    assert identity.selected_by("anywhere") and not identity.selected_by("infra")
    both = ReferenceStore({("acme", "alice"): (one, two)}, versions, resolver, week).open()
    with pytest.raises(LedgerError) as refused:
        both.submit(principal, request, NOW)
    assert refused.value.code is ErrorCode.PROJECT_NOT_AUTHORIZED


def test_a_caller_is_judged_before_the_directory_is_looked_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installation = _defaulted(tmp_path)
    checkout = _checkout(tmp_path / "work" / "scratch")
    looked: list[str] = []
    toplevel = resolve.toplevel

    def recorded(path: str) -> str | None:
        looked.append(path)
        return toplevel(path)

    monkeypatch.setattr(resolve, "toplevel", recorded)
    stranger = Principal(id="mallory", tenant="acme", auth="local_process")
    configuration = installation.configuration()
    for named in ("infra", "anywhere", None):
        with pytest.raises(Refused) as refused:
            configuration.pin(stranger, _request(installation, checkout, project=named))
        assert refused.value.code is ErrorCode.PROJECT_NOT_AUTHORIZED
    installation.rewrite(
        TRUSTED_POLICY_FILE, lambda trusted: trusted.update(allowed_modes=["plan"])
    )
    for named in ("infra", "anywhere", None):
        with pytest.raises(Refused) as refused:
            installation.configuration().pin(
                installation.principal, _request(installation, checkout, project=named)
            )
        assert refused.value.code is ErrorCode.MODE_NOT_ALLOWED
    assert looked == []
    installation.rewrite(
        TRUSTED_POLICY_FILE, lambda trusted: trusted.update(allowed_modes=["plan", "execute"])
    )
    # A workspace a project binds stays its project's for a caller it is not granted to.
    installation.rewrite(
        BINDINGS_FILE,
        lambda bindings: (
            bindings["identities"].append({"principal": "bob", "tenant": "acme"})
            or bindings.update(accounts=[])
        ),
    )
    installation.rewrite(
        TRUSTED_POLICY_FILE, lambda trusted: trusted["grants"][1].update(principals=["bob"])
    )
    refused_bound = _refused(installation, installation.repository)
    assert refused_bound.code is ErrorCode.PROJECT_NOT_AUTHORIZED
    # A project granted here to somebody else is not taken for a checkout's own one.
    looked.clear()
    assert _refused(installation, checkout, project="infra").code is (
        ErrorCode.PROJECT_NOT_AUTHORIZED
    )
    assert looked == []
    # A caller whose one grant is the default is routed in a checkout no project binds.
    assert _pin(installation, checkout).default


def test_a_replay_answers_only_for_the_run_the_request_still_selects() -> None:
    request = TaskRequest.parse(
        json.loads((VALID / "TaskRequest" / "execute-text-no-project.json").read_text())
    )
    caller = Caller(principal=Principal(id="alice", tenant="acme", auth="local_process"))
    root = request.workspace.cwd
    workspace = GrantedWorkspace(repository="workspace", root=root, base_revision="a" * 40)
    one = Grant(project="anywhere", modes=frozenset({Mode.EXECUTE}), workspaces=(workspace,))
    two = Grant(project="infra", modes=frozenset({Mode.EXECUTE}), workspaces=(workspace,))
    versions = ConfigVersions(
        router="0", registry="1", trusted_policy="1", project_config="d", project_policy="d"
    )
    store = ReferenceStore(
        {("acme", "alice"): (one,)}, versions, lambda cwd: cwd, timedelta(days=7)
    )
    ledger = store.open()
    first = ledger.submit(caller, request, NOW)
    again = ledger.submit(caller, request, NOW)
    assert (again.run_id, again.created) == (first.run_id, False)
    # The operator moved the directory to another grant: the old run is not this request's.
    ledger._authority = {("acme", "alice"): (two,)}  # type: ignore[attr-defined]
    with pytest.raises(LedgerError) as refused:
        ledger.submit(caller, request, NOW)
    assert refused.value.code is ErrorCode.PROJECT_NOT_AUTHORIZED
    assert len(ledger._state.runs) == 1  # type: ignore[attr-defined]


def test_only_a_run_the_request_makes_keeps_a_snapshot(tmp_path: Path) -> None:
    from test_ledger import CALLER, FALLBACK, _store

    store = _store(tmp_path)
    ledger = store.open()
    kept: list[str] = []
    request = FALLBACK.request
    first = ledger.submit(CALLER, request, NOW, accepted=lambda: kept.append("first"))
    again = ledger.submit(CALLER, request, NOW, accepted=lambda: kept.append("again"))
    assert first.created and not again.created and kept == ["first"]
    other = request.model_copy(update={"task": request.task.model_copy(update={"text": "Other."})})
    with pytest.raises(LedgerError):
        ledger.submit(CALLER, other, NOW, accepted=lambda: kept.append("other"))
    assert kept == ["first"]
    # Many at once with one key: one run, one snapshot kept.
    fresh = request.model_copy(update={"idempotency_key": "key-many-0001"})
    barrier = threading.Barrier(4)
    answers: list[bool] = []

    def submit() -> None:
        barrier.wait()
        answers.append(
            ledger.submit(CALLER, fresh, NOW, accepted=lambda: kept.append("many")).created
        )

    threads = [threading.Thread(target=submit) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(answers) == [False, False, False, True] and kept.count("many") == 1

    # What the step raises, the run is not made.
    def refuse() -> None:
        raise LedgerError(ErrorCode.WORKSPACE_NOT_AUTHORIZED, "the snapshot is not kept")

    last = request.model_copy(update={"idempotency_key": "key-last-0001"})
    with pytest.raises(LedgerError):
        ledger.submit(CALLER, last, NOW, accepted=refuse)
    assert ledger.submit(CALLER, last, NOW).created


def test_a_directory_s_snapshot_is_kept_once_its_run_is_accepted(tmp_path: Path) -> None:
    installation = _defaulted(tmp_path)
    notes = _notes(tmp_path / "notes")
    configuration = installation.configuration()
    run = configuration.pin(installation.principal, _request(installation, notes))
    store = Path(directories.store_of(str(installation.state)))
    assert _git(store, "for-each-ref").strip() == ""
    assert configuration.refresh(run) is None
    configuration.keep(run)
    assert configuration.refresh(run) is not None


def test_the_command_line_shows_a_default_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    installation = _defaulted(tmp_path)
    notes = _notes(tmp_path / "notes")
    code = cli.main(
        ["config", "project", "--dir", str(installation.directory), "--workspace", str(notes)]
    )
    shown = capsys.readouterr().out
    assert code == 0, shown
    assert "project         anywhere (default)" in shown
    assert "directory snapshot" in shown
    assert not installation.state.exists()


def test_the_git_of_a_snapshot_reads_nothing_of_the_person_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A filter the person's configuration names is not run, and ignored files stay out."""
    installation = _defaulted(tmp_path)
    notes = _notes(tmp_path / "notes")
    (notes / ".gitattributes").write_text("*.md filter=evil\n")
    (notes / ".gitignore").write_text("secret.txt\n")
    (notes / "secret.txt").write_text("nope\n")
    marker = tmp_path / "ran"
    home = tmp_path / "gitconfig-home"
    home.mkdir()
    (home / ".gitconfig").write_text(f'[filter "evil"]\n\tclean = touch {marker}; cat\n')
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / ".gitconfig"))
    run = _pin(installation, notes)
    store = directories.store_of(str(installation.state))
    listed = _git(Path(store), "ls-tree", "-r", "--name-only", run.workspace.base_revision)
    assert "secret.txt" not in listed.splitlines() and "todo.md" in listed.splitlines()
    assert not marker.exists()


# --- a run in a directory, carried out -------------------------------------------------------


def _directory_machine(base: Path, **more: Any) -> tuple[Any, Path]:
    """The executor's machine with a default project, and a directory in no repository."""
    import yaml
    from test_executor import machine

    here = machine(base, **more)
    trusted = yaml.safe_load((here.directory / TRUSTED_POLICY_FILE).read_text())
    trusted["version"] = "2"
    trusted["grants"].insert(0, {"project": "anywhere", "principals": ["alice"]})
    trusted["default_project"] = "anywhere"
    _write(here.directory / TRUSTED_POLICY_FILE, trusted)
    here.store.reload()
    notes = base / "notes"
    (notes / "docs").mkdir(parents=True)
    notes.chmod(0o755)
    (notes / "docs" / "README.md").write_text("The monitoring role checks teh disks.\n")
    (notes / "docs" / "a.md").write_text("Alpha has a typo: teh.\n")
    return here, notes


def _asked(cwd: Path, text: str, key: str = "key-dir-0001") -> TaskRequest:
    return TaskRequest.parse(
        {
            "contract_version": "1",
            "mode": "execute",
            "task": {"text": text},
            "workspace": {"cwd": str(cwd)},
            "idempotency_key": key,
            "client": {"name": "cli", "version": "0.1.0"},
        }
    )


def test_a_run_in_a_directory_is_carried_out_on_the_router_s_snapshot(tmp_path: Path) -> None:
    here, notes = _directory_machine(tmp_path)
    before = {p: p.read_bytes() for p in notes.rglob("*") if p.is_file()}
    submitted = here.served.submit(_asked(notes, "Fix the typo in docs/README.md."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    assert result.patch is not None
    subject = result.patch.subject
    store = Path(os.path.realpath(directories.store_of(str(here.state))))
    assert _git(store, "rev-parse", f"refs/directories/{subject.base_revision}") == (
        subject.base_revision
    )
    # The run's work is its patch and the patch's file; no branch is made, the store's
    # included (ADR 0023).
    assert result.patch.file is not None
    assert "+The monitoring role checks the disks." in Path(result.patch.file).read_text()
    branch = f"refs/heads/autoroute/{submitted.run_id}"
    assert (
        subprocess.run(
            ["git", "-C", str(store), "rev-parse", "--verify", "--quiet", branch],
            capture_output=True,
            check=False,
        ).returncode
        != 0
    )
    # The directory is as it was, and nothing was begun to write it: delivery into a
    # directory in no repository is TCD-93's.
    assert {p: p.read_bytes() for p in notes.rglob("*") if p.is_file()} == before
    assert result.delivery is None and result.external_actions == ()
    identity = here.ledger.identity(submitted.run_id)
    assert (identity.project, identity.workspace.root) == ("anywhere", str(notes))
    # The snapshot is in no branch of the person's: nothing is said of one.
    said = " ".join(event.message for event in here.served.status(submitted.run_id).progress)
    assert "handed over" in said or "integration" in said or said
    assert "no longer contains" not in said


def test_a_checkout_s_own_project_is_routed_under_the_default_from_end_to_end(
    tmp_path: Path,
) -> None:
    """The hook names the project the documents name; the run is the default's, narrowed."""
    here, _ = _directory_machine(tmp_path)
    own = _own()
    own[PROJECT_FILE]["context"] = {"jira_projects": []}
    checkout = _checkout(
        tmp_path / "work" / "own",
        own | {"docs/README.md": "The monitoring role checks teh disks.\n"},
    )
    asked = _asked(checkout, "Fix the typo in docs/README.md.", key="key-own-0001")
    asked = asked.model_copy(update={"project": "notes"})
    submitted = here.served.submit(asked)
    identity = here.ledger.identity(submitted.run_id)
    assert (identity.project, identity.documents_of) == ("anywhere", "notes")
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)


def test_a_replay_is_answered_whatever_the_directory_holds_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request whose key names a run is authorized as it is now and answered with that run:
    the directory is not read again, so its bounds do not apply; a revoked grant does."""
    from agent_router.interface import Refused as Answered

    here, notes = _directory_machine(tmp_path)
    monkeypatch.setattr(directories, "MAX_FILES", 4)
    asked = _asked(notes, "Say what the notes are about.")
    first = here.served.submit(asked)
    for number in range(3):
        (notes / f"more-{number}.md").write_text("x\n")
    again = here.served.submit(asked)
    assert (again.run_id, again.created) == (first.run_id, False)
    with pytest.raises(Answered) as refused:
        here.served.submit(_asked(notes, "Another task.", key="key-dir-0002"))
    assert refused.value.error.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    import yaml

    trusted = yaml.safe_load((here.directory / TRUSTED_POLICY_FILE).read_text())
    trusted["version"] = "3"
    trusted.pop("default_project")
    trusted["grants"].pop(0)
    _write(here.directory / TRUSTED_POLICY_FILE, trusted)
    assert not here.store.reload().problems
    with pytest.raises(Answered) as revoked:
        here.served.submit(asked)
    assert revoked.value.error.code is ErrorCode.PROJECT_NOT_AUTHORIZED


def test_a_pin_that_did_not_read_its_directory_makes_no_run(tmp_path: Path) -> None:
    """Authorized without reading the directory, for a key that names a run: if that run is
    not there when the request is recorded, nothing is made of the pin."""
    installation = _defaulted(tmp_path)
    notes = _notes(tmp_path / "notes")
    _pin(installation, notes)
    configuration = installation.configuration()
    plain = _checkout(tmp_path / "work" / "plain")
    for where in (notes, plain, installation.repository):
        request = _request(installation, where)
        run = configuration.pin(installation.principal, request, capture=False)
        assert not run.captured, where
        with pytest.raises(Refused) as refused:
            configuration.keep(run)
        assert refused.value.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
        assert "submit the task again" in str(refused.value)


def test_a_bound_project_s_versions_are_given_their_meaning_only_by_a_run_made(
    tmp_path: Path,
) -> None:
    """A pin compares a bound project's versions; only the step that records a run gives
    them their meaning, so a replay or a refusal leaves the project's history as it was."""
    installation = _defaulted(tmp_path)
    store = installation.store()
    configuration = Configuration(store)
    run = configuration.pin(installation.principal, _request(installation, installation.repository))
    assert not run.default
    key = f"{run.definition.policy.project}:{POLICY_FILE}"
    assert store.log.digest_of(key, run.versions.project_policy) is None
    configuration.keep(run)
    assert store.log.digest_of(key, run.versions.project_policy) is not None


def test_a_replay_is_not_answered_where_the_request_leads_elsewhere_now(tmp_path: Path) -> None:
    """The run a key names is the answer only while the request leads where it led: not
    once its directory became a checkout, whose commits go elsewhere; a checkout's commits
    since change nothing."""
    from agent_router.interface import Refused as Answered

    here, notes = _directory_machine(tmp_path)
    asked = _asked(notes, "Say what the notes are about.")
    here.served.submit(asked)
    _git(notes, "init", "-q", "-b", "main")
    _commit(notes, {"README.md": "a checkout now\n"}, "start")
    with pytest.raises(Answered) as refused:
        here.served.submit(asked)
    assert refused.value.error.code is ErrorCode.PROJECT_NOT_AUTHORIZED
    asked = _asked(notes, "Say what the notes are about.", key="key-dir-0003")
    first = here.served.submit(asked)
    _commit(notes, {"README.md": "edited\n"}, "edit")
    again = here.served.submit(asked)
    assert (again.run_id, again.created) == (first.run_id, False)


def test_a_request_is_recorded_under_the_documents_it_was_authorized_by(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The documents are read once for a request: the grant that authorized it is the one
    the ledger records it by, not one read after the pin."""
    here, notes = _directory_machine(tmp_path)
    served = here.served
    order: list[str] = []
    reload, pin, submit = served._reload, served._configuration.pin, served._ledger.submit

    def reading() -> Any:
        order.append("read")
        return reload()

    def pinning(*given: Any, **named: Any) -> Any:
        order.append("pin")
        return pin(*given, **named)

    def recording(*given: Any, **named: Any) -> Any:
        order.append("record")
        return submit(*given, **named)

    monkeypatch.setattr(served, "_reload", reading)
    monkeypatch.setattr(served._configuration, "pin", pinning)
    monkeypatch.setattr(served._ledger, "submit", recording)
    assert served.submit(_asked(notes, "Say what the notes are about.")).created
    assert order == ["read", "pin", "record"]


def test_versions_are_kept_only_for_a_run_that_is_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A replay, a refused replay and a run that is not made record no version; and what a
    failed step leaves names its content, so it holds nobody to anything."""
    from agent_router.interface import Refused as Answered

    here, _ = _directory_machine(tmp_path)
    log = here.store.log

    def files(version: str, project: str = "notes", **policy: Any) -> dict[str, Any]:
        own = _own(project, **policy)
        own[PROJECT_FILE] |= {"version": version, "context": {"jira_projects": []}}
        own[POLICY_FILE]["version"] = version
        return own

    def logged(where: Path) -> bool:
        definition = read_definition(where, _git(where, "rev-parse", "HEAD"))
        both = resolve._both(definition.config_digest, definition.policy_digest)
        label = resolve._named(definition.policy.version, both)
        key = f"anywhere/{definition.policy.project}:{POLICY_FILE}"
        return log.digest_of(key, label) is not None

    checkout = _checkout(tmp_path / "work" / "own", files("1"))
    asked = _asked(checkout, "Say hello.", key="key-own-0002")
    first = here.served.submit(asked)
    assert first.created and logged(checkout)
    _commit(checkout, files("2"), "version 2")
    again = here.served.submit(asked)
    assert (again.run_id, again.created) == (first.run_id, False) and not logged(checkout)
    _commit(checkout, files("3", "workbook"), "renamed")
    with pytest.raises(Answered) as refused:
        here.served.submit(asked)
    assert refused.value.error.code is ErrorCode.PROJECT_NOT_AUTHORIZED
    assert not logged(checkout)
    # A step after the versions are recorded fails: the run is not made, and another content
    # of the same version is accepted all the same.
    _commit(checkout, files("2"), "version 2 again")
    configuration = here.served._configuration  # type: ignore[attr-defined]
    keep = configuration.keep

    def failing(run: RunConfiguration) -> None:
        keep(run)
        raise Refused(ErrorCode.WORKSPACE_NOT_AUTHORIZED, "the step after it failed")

    monkeypatch.setattr(configuration, "keep", failing)
    with pytest.raises(Answered):
        here.served.submit(_asked(checkout, "Say hello.", key="key-own-0003"))
    monkeypatch.setattr(configuration, "keep", keep)
    _commit(checkout, files("2", allowed_models=["claude-sonnet"]), "version 2, other content")
    assert here.served.submit(_asked(checkout, "Say hello.", key="key-own-0004")).created


def test_a_plan_that_splits_the_edits_of_a_directory_is_turned_down(tmp_path: Path) -> None:
    from test_executor import REVIEWS, _plan, _writer

    split = _plan(
        _writer("one", "Fix docs/a.md."),
        {**_writer("two", "Fix docs/a.md again.", after=("one",))},
    )
    # Codex reviews: in a checkout the split owes reviews by another maker (ADR 0022).
    here, notes = _directory_machine(tmp_path, plan=split, codex=REVIEWS)
    submitted = here.served.submit(_asked(notes, "Tidy the notes."))
    here.run(submitted.run_id)
    result = here.served.result(submitted.run_id)
    assert result.status != "completed"
    assert not any(one.node in ("one", "two") for one in result.agent_runs)
    said = " ".join(blocker.message for blocker in result.blockers) + str(result.error)
    assert "changed in one step" in said
    # A review that does not wait for the writer reads nothing of its work.
    early = _plan(
        {
            "id": "look",
            "role": "reviewer",
            "title": "Review",
            "instructions": "Read the change.",
            "write_scope": [],
        },
        _writer("one", "Fix docs/a.md.", after=("look",)),
    )
    there_early, notes_early = _directory_machine(tmp_path / "early", plan=early)
    first = there_early.served.submit(_asked(notes_early, "Tidy the notes first."))
    there_early.run(first.run_id)
    result = there_early.served.result(first.run_id)
    assert not any(one.node in ("look", "one") for one in result.agent_runs)
    said = " ".join(blocker.message for blocker in result.blockers) + str(result.error)
    assert "do not wait for the writer" in said
    # The same plan in a checkout is taken: its first writer is started.
    there = _checkout(tmp_path / "work" / "plain", {"docs/a.md": "Alpha has a typo: teh.\n"})
    again = here.served.submit(_asked(there, "Tidy the notes.", key="key-dir-0002"))
    here.run(again.run_id)
    assert "one" in {one.node for one in here.served.result(again.run_id).agent_runs}


def test_a_place_shown_besides_a_child_s_own_is_never_one_of_the_router_s(
    tmp_path: Path,
) -> None:
    """The Python the relay needs, a server's program, a certificate (ADR 0026): shown to a
    child read-only besides its places, none of them is one of the router's own, nor lies in
    one. The directory a dispatch's desk made among them is the dispatch's own."""
    from agent_router.runtime.sandbox import Place, Sandbox, SandboxError

    python = (tmp_path / "python").resolve()
    (python / "lib").mkdir(parents=True)
    boxes = Sandbox(program=Path("/bin/true"), hidden=lambda: [python])
    refused = "besides its own is, or lies in, one of the router's"
    with pytest.raises(SandboxError, match=refused):
        boxes.arguments([Place(python, auxiliary=True)], tmp_path)
    with pytest.raises(SandboxError, match=refused):
        boxes.wrap(
            ["/bin/true"],
            workdir=tmp_path,
            writable=False,
            private=tmp_path,
            home=None,
            also=[python],
        )
    # What lies in it is masked, as before.
    inside = Sandbox(hidden=lambda: [python / "lib"])
    given = inside.arguments([Place(python, auxiliary=True)], tmp_path)
    assert str(python / "lib") in given[given.index(str(python)) + 1 :]
    # Nor one that lies in a directory of the router's: a mask hides only what is known.
    state = (tmp_path / "state").resolve()
    work = (tmp_path / "work").resolve()
    work.mkdir()
    (state / "venv" / "bin").mkdir(parents=True)
    (state / "run-1.tools").mkdir()
    (state / "run-1").mkdir()
    tree = Sandbox(program=Path("/bin/true"), hidden=lambda: [state])
    with pytest.raises(SandboxError, match=refused):
        tree.arguments([Place(state / "venv" / "bin", auxiliary=True)], tmp_path)
    with pytest.raises(SandboxError, match=refused):
        tree.wrap(
            ["/bin/true"],
            workdir=work,
            writable=False,
            private=state / "run-1",
            home=None,
            also=[state / "venv"],
        )
    # The dispatch's own relay directory is shown there, read-only, as its other places are.
    started = tree.wrap(
        ["/bin/true"],
        workdir=work,
        writable=False,
        private=state / "run-1",
        home=None,
        relay=state / "run-1.tools",
    )
    at = started.index(str(state / "run-1.tools"))
    assert started[at - 1] == "--ro-bind" and started[at + 1] == str(state / "run-1.tools")
    # In the child's own home, what it is shown besides is its own (its client's program).
    login = (tmp_path / "login").resolve()
    (login / "bin").mkdir(parents=True)
    homes = Sandbox(program=Path("/bin/true"), hidden=lambda: [login])
    homes.arguments([Place(login / "bin", auxiliary=True)], tmp_path, own=login)
    with pytest.raises(SandboxError, match=refused):
        homes.arguments([Place(login / "bin", auxiliary=True)], tmp_path)
