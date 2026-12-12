"""The configuration of an installation: loading, reloading, and what a run is pinned to.

Every test builds a real installation in a temporary directory: the operator's
three documents as files, and a git repository that carries the project's two.
"""

from __future__ import annotations

import copy
import fcntl
import json
import os
import pwd
import secrets
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import ROOT
from pydantic import ValidationError

from agent_router import basics, cli
from agent_router.config import (
    BINDINGS_FILE,
    POLICY_FILE,
    PROJECT_FILE,
    REGISTRY_FILE,
    TRUSTED_POLICY_FILE,
    ConfigError,
    ConfigStore,
    Configuration,
    CredentialError,
    FileVersionLog,
    MemoryVersionLog,
    Refused,
    RunConfiguration,
    credentials,
    load,
    readiness_problems,
    resolve_credential,
)
from agent_router.config import repository as git_reader
from agent_router.config.credentials import GIVEN_AWAY, UNSENDABLE, UNUSED
from agent_router.config.documents import MAX_BYTES, content_digest, decode, parse
from agent_router.config.repository import toplevel
from agent_router.config.store import VERSION_LOG_FILE
from agent_router.contracts import (
    Candidate,
    ErrorCode,
    Mode,
    ModelRegistry,
    Principal,
    ProjectPolicy,
    RiskLevel,
    Role,
    Sensitivity,
    TaskRequest,
    TaskResult,
    TrustedPolicy,
    UseMode,
    decide,
    effective_policy,
    harness,
    restricted,
    source_allowed,
)
from agent_router.contracts.identity import ConfigVersions, Lineage, RunIdentity
from agent_router.contracts.lifecycle import Caller, LedgerError, ReferenceStore
from agent_router.contracts.project import LocalBindings
from agent_router.contracts.registry import ModelEntry
from agent_router.runtime import process

VALID = ROOT / "fixtures/v1/valid"
INTERACTIVE = UseMode.PERSONAL_INTERACTIVE
#: A text no fixture contains: where it shows up, a document was repeated.
CANARY = "zzcanary"
NOW = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)


def _fixture(kind: str, name: str) -> dict[str, Any]:
    document = yaml.safe_load((VALID / kind / name).read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def _write(path: Path, document: Any) -> None:
    """Write a document as its owner alone may: the tests do not depend on a umask."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o755)
    text = document if isinstance(document, str) else yaml.safe_dump(document, sort_keys=False)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o644)


def _git(repository: Path, *arguments: str) -> str:
    done = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "commit.gpgsign=false",
            "-C",
            str(repository),
            *arguments,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def _commit(repository: Path, files: dict[str, Any], message: str = "change") -> str:
    for name, document in files.items():
        _write(repository / name, document)
    _git(repository, "add", "-A")
    _git(repository, "commit", "-q", "-m", message)
    return _git(repository, "rev-parse", "HEAD")


@dataclass
class Installation:
    """One machine: a configuration directory, a state directory and a bound repository."""

    directory: Path
    state: Path
    repository: Path
    principal: Principal
    documents: dict[str, dict[str, Any]]

    def rewrite(self, name: str, change: Callable[[dict[str, Any]], None]) -> None:
        change(self.documents[name])
        _write(self.directory / name, self.documents[name])

    def store(self) -> ConfigStore:
        return ConfigStore(self.directory, MemoryVersionLog())

    def configuration(self) -> Configuration:
        return Configuration(self.store())

    def request(self, name: str = "execute-text.json", **changes: Any) -> TaskRequest:
        document = json.loads((VALID / "TaskRequest" / name).read_text(encoding="utf-8"))
        document["workspace"] = {"cwd": str(self.repository)}
        document.update(changes)
        return TaskRequest.parse(document)


def _project_files(policy: str = "infra-narrowing.yaml") -> dict[str, Any]:
    return {
        PROJECT_FILE: _fixture("ProjectConfig", "infra.yaml"),
        POLICY_FILE: _fixture("ProjectPolicy", policy),
    }


def _install(
    base: Path, bindings: str, principal: str, repository: Path | None = None
) -> Installation:
    """An installation from the fixture documents, with the machine's paths made real."""
    home = base / "home"
    home.mkdir(parents=True)
    if repository is None:
        repository = base / "work" / "infra-live"
        repository.mkdir(parents=True)
        _git(repository, "init", "-q", "-b", "master")
        _commit(repository, _project_files(), "project definition")
    local = _fixture("LocalBindings", bindings)
    local["projects"][0]["workspaces"][0]["path"] = str(repository)
    local["state_dir"] = str(base / "state")
    for account in local.get("accounts", ()):
        account["home"] = str(home)
    documents = {
        REGISTRY_FILE: _fixture("ModelRegistry", "three-manufacturers.yaml"),
        TRUSTED_POLICY_FILE: _fixture("TrustedPolicy", "acme.yaml"),
        BINDINGS_FILE: local,
    }
    directory = base / "config"
    for name, document in documents.items():
        _write(directory / name, document)
    return Installation(
        directory=directory,
        state=base / "state",
        repository=repository,
        principal=Principal(id=principal, tenant="acme", auth="local_process"),
        documents=documents,
    )


@pytest.fixture
def gateway(tmp_path: Path) -> Installation:
    return _install(tmp_path / "gateway", "gateway.yaml", "alice")


def _problems(error: ConfigError) -> list[str]:
    return [str(problem) for problem in error.problems]


def _accepted(
    configuration: Configuration, principal: Principal, request: TaskRequest
) -> RunConfiguration:
    """A request pinned and accepted, as the ledger does: what the run is kept by is kept."""
    run = configuration.pin(principal, request)
    configuration.keep(run)
    return run


def _refused(installation: Installation, **changes: Any) -> Refused:
    with pytest.raises(Refused) as refused:
        _accepted(
            installation.configuration(), installation.principal, installation.request(**changes)
        )
    return refused.value


# --- loading ----------------------------------------------------------------------------------


def test_an_installation_loads_and_says_what_it_can_run(gateway: Installation) -> None:
    snapshot = load(gateway.directory)
    assert (snapshot.registry.version, snapshot.trusted.version) == ("2026.12.1", "3")
    assert set(snapshot.digests) == {REGISTRY_FILE, TRUSTED_POLICY_FILE}
    assert snapshot.unusable() == {}


def test_a_shared_registry_lists_more_than_one_machine_runs(tmp_path: Path) -> None:
    """Bob's laptop has no Claude login and not Alice's Codex login."""
    laptop = _install(tmp_path, "laptop-direct-mcp.yaml", "bob")
    assert load(laptop.directory).unusable() == {
        "claude-sonnet": "account",
        "claude-haiku": "account",
        "gpt-codex": "account",
    }


def test_adding_a_compatible_model_is_a_change_of_the_registry_only(gateway: Installation) -> None:
    def add(registry: dict[str, Any]) -> None:
        kimi = next(entry for entry in registry["models"] if entry["id"] == "kimi-coder")
        registry["models"].append({**copy.deepcopy(kimi), "id": "kimi-next", "model": "kimi-k3"})
        registry["version"] = "2026.12.2"

    gateway.rewrite(REGISTRY_FILE, add)
    # The project inherits the operator's ceiling, which allows the manufacturer.
    _commit(
        gateway.repository,
        {POLICY_FILE: {**_fixture("ProjectPolicy", "infra-inherit.yaml"), "version": "2"}},
    )
    run = gateway.configuration().pin(gateway.principal, gateway.request())
    assert run.versions.registry == "2026.12.2"
    assert "kimi-next" in run.eligibility(Sensitivity.PUBLIC, INTERACTIVE).eligible_models


def test_a_model_for_an_adapter_the_router_lacks_cannot_be_enabled(gateway: Installation) -> None:
    def rename(registry: dict[str, Any]) -> None:
        registry["models"][3]["runtime_adapter"] = "something-new"

    gateway.rewrite(REGISTRY_FILE, rename)
    with pytest.raises(ConfigError) as refused:
        load(gateway.directory)
    assert _problems(refused.value) == [
        "registry.yaml: models/3/runtime_adapter: model 'kimi-coder' is enabled for a runtime "
        "adapter the router does not have"
    ]
    gateway.rewrite(REGISTRY_FILE, lambda registry: registry["models"][3].update(enabled=False))
    assert load(gateway.directory).registry.get("kimi-coder") is not None


def _duplicate(registry: dict[str, Any]) -> None:
    registry["models"][1]["id"] = "claude-sonnet"


def _no_manufacturer(registry: dict[str, Any]) -> None:
    del registry["models"][3]["manufacturer"]


def _login_on_a_key_adapter(registry: dict[str, Any]) -> None:
    registry["models"][2]["runtime_adapter"] = "openai-compatible"


def _quota_without_window(registry: dict[str, Any]) -> None:
    registry["models"][3]["quota"] = {"kind": "fixed", "limit": 200}


def _unlimited(registry: dict[str, Any]) -> None:
    registry["models"][3]["quota"] = {"kind": "unlimited"}


def _another_tenant(registry: dict[str, Any]) -> None:
    registry["models"][3]["tenant"] = "globex"


def _reseller(registry: dict[str, Any]) -> None:
    registry["models"][0]["provider"] = "some-gateway"


def _relayed_token(registry: dict[str, Any]) -> None:
    registry["models"][0]["auth"]["credential"] = "env:CLAUDE_CODE_OAUTH_TOKEN"


def _mislabelled_login(registry: dict[str, Any]) -> None:
    registry["models"][2].update(manufacturer="anthropic", provider="anthropic")


def _silent_api(registry: dict[str, Any]) -> None:
    registry["models"][0]["cost"] = {
        "kind": "metered",
        "input_usd_per_mtok": "3",
        "output_usd_per_mtok": "15",
    }


@pytest.mark.parametrize(
    ("change", "where", "message"),
    [
        (_duplicate, "(document)", "model ids must be unique"),
        (_no_manufacturer, "models/3/manufacturer", "Field required"),
        (_login_on_a_key_adapter, "models/2/auth/mode", "does not support 'native_subscription'"),
        (_quota_without_window, "models/3/quota", "only a fixed quota states a limit"),
        (_unlimited, "models/3/quota/kind", "Input should be"),
        (_another_tenant, "(document)", "of another tenant"),
        (_reseller, "models/0", "never by a reseller or a gateway"),
        (_relayed_token, "models/0/auth", "stays inside its native runtime"),
        (_silent_api, "models/0", "metered cost belongs to API-key auth"),
        (_mislabelled_login, "models/2/manufacturer", "the login of 'codex' is openai's"),
    ],
)
def test_a_registry_that_must_not_be_used_is_refused(
    gateway: Installation, change: Callable[[dict[str, Any]], None], where: str, message: str
) -> None:
    gateway.rewrite(REGISTRY_FILE, change)
    with pytest.raises(ConfigError) as refused:
        load(gateway.directory)
    (problem,) = refused.value.problems
    assert (problem.document, problem.where) == (REGISTRY_FILE, where)
    assert message in problem.message


def test_a_step_to_an_account_that_may_bill_needs_consent(gateway: Installation) -> None:
    """Only a subscription is known not to bill per use. An unknown price is not a price of zero."""
    assert load(gateway.directory).registry.paid_fallback("gpt-codex", "kimi-coder")
    gateway.rewrite(
        REGISTRY_FILE, lambda registry: registry["models"][3].update(cost={"kind": "unknown"})
    )
    registry = load(gateway.directory).registry
    assert registry.paid_fallback("gpt-codex", "kimi-coder")
    assert not registry.paid_fallback("claude-sonnet", "gpt-codex")


def test_every_problem_of_every_document_is_reported_at_once(gateway: Installation) -> None:
    gateway.rewrite(REGISTRY_FILE, _no_manufacturer)
    gateway.rewrite(TRUSTED_POLICY_FILE, lambda policy: policy.update(review_from="critical"))
    gateway.rewrite(BINDINGS_FILE, lambda bindings: bindings.update(state_dir="relative/state"))
    with pytest.raises(ConfigError) as refused:
        load(gateway.directory)
    assert {problem.document for problem in refused.value.problems} == {
        REGISTRY_FILE,
        TRUSTED_POLICY_FILE,
        BINDINGS_FILE,
    }


def _foreign_identity(bindings: dict[str, Any]) -> None:
    bindings["identities"][0]["tenant"] = "globex"


def _foreign_account(bindings: dict[str, Any]) -> None:
    bindings["accounts"][0]["tenant"] = "globex"


def _two_people(bindings: dict[str, Any]) -> None:
    bindings["identities"].append({"principal": "bob", "tenant": "acme"})


def _ungranted_project(bindings: dict[str, Any]) -> None:
    bindings["projects"][0]["project"] = "payroll"


def _client_of_no_adapter(bindings: dict[str, Any]) -> None:
    bindings["runtimes"] = [{"runtime_adapter": "aider", "program": "/usr/local/bin/aider"}]


@pytest.mark.parametrize(
    ("change", "where", "message"),
    [
        (_foreign_identity, "identities/0/tenant", "no trusted policy"),
        (_foreign_account, "accounts/0/tenant", "another tenant than the policy's"),
        (_two_people, "accounts", "a native login belongs to one person"),
        (_ungranted_project, "projects/0/project", "granted to nobody on this machine"),
        (_client_of_no_adapter, "runtimes/0/runtime_adapter", "the router does not have"),
    ],
)
def test_bindings_that_do_not_fit_the_policy_are_refused(
    gateway: Installation, change: Callable[[dict[str, Any]], None], where: str, message: str
) -> None:
    gateway.rewrite(BINDINGS_FILE, change)
    with pytest.raises(ConfigError) as refused:
        load(gateway.directory)
    found = [problem for problem in refused.value.problems if problem.where == where]
    assert found and message in found[0].message, _problems(refused.value)


@pytest.mark.parametrize(
    ("text", "where", "message"),
    [
        ("a: 1\na: 2\n", "line 2", "a key written twice"),
        ("a: 1\nb: &x [1]\n", "line 2", "an anchor; write the value out"),
        ("a: [1]\nb: *x\n", "line 2", "an alias; write the value out"),
        ("a: 1\nb: !!timestamp 2026-12-02\n", "line 2", "an explicit tag"),
        ("a: !!python/name:os.system x\n", "line 1", "an explicit tag"),
        ("a: 1\n<<: {b: 2}\n", "line 2", "a key that is not a scalar"),
        ("? [1, 2]\n: 3\n", "line 1", "a key that is not a scalar"),
        ("a: [1, 2\n", "line 2", "not well-formed YAML"),
    ],
)
def test_a_document_is_plain_yaml(text: str, where: str, message: str) -> None:
    with pytest.raises(ConfigError) as refused:
        decode(text.encode(), "registry.yaml")
    (problem,) = refused.value.problems
    assert (problem.where, problem.message) == (where, message)


@pytest.mark.parametrize(
    "text",
    [
        "key: [sk-live-51Habcdef\n",
        "key: !sk-live-51Habcdef value\n",
        "key: *sk-live-51Habcdef\n",
        "key: 'sk-live-51Habcdef\n",
        "sk-live-51Habcdef: 1\nsk-live-51Habcdef: 2\n",
    ],
)
def test_the_parsers_own_words_are_not_passed_on(text: str) -> None:
    """A parser explains itself by quoting what it read."""
    with pytest.raises(ConfigError) as refused:
        decode(text.encode(), "registry.yaml")
    assert "sk-live" not in str(refused.value)


def test_a_document_is_small_text_and_a_date_stays_what_was_written() -> None:
    assert decode(b"verified_on: 2026-12-02\ncount: 3\n", "x") == {
        "verified_on": "2026-12-02",
        "count": 3,
    }
    for data in (b"a: " + b"x" * MAX_BYTES, b"\xff\xfe"):
        with pytest.raises(ConfigError):
            decode(data, "x")


@pytest.mark.parametrize(
    ("change", "where"),
    [
        (lambda entry: entry["auth"].update(credential="sk-live-51Habcdef"), "auth/credential"),
        (lambda entry: entry.update({"sk-live-51Habcdef": True}), "(unknown field)"),
        (lambda entry: entry["auth"].update({"sk-live-51Habcdef": "x"}), "auth/(unknown field)"),
        (lambda entry: entry["quota"].update(kind="sk-live-51Habcdef"), "quota/kind"),
    ],
)
def test_a_refusal_does_not_repeat_the_document(
    gateway: Installation, change: Callable[[dict[str, Any]], None], where: str
) -> None:
    """A document can be wrong because somebody pasted a secret into it, as a value or as a key."""
    gateway.rewrite(REGISTRY_FILE, lambda registry: change(registry["models"][3]))
    with pytest.raises(ConfigError) as refused:
        load(gateway.directory)
    assert "sk-live" not in str(refused.value)
    assert f"models/3/{where}" in [problem.where for problem in refused.value.problems]


@pytest.mark.parametrize("target", ["file", "directory"])
def test_policy_that_others_can_write_is_not_the_operators(
    gateway: Installation, target: str
) -> None:
    path = gateway.directory / TRUSTED_POLICY_FILE
    changed = path if target == "file" else path.parent
    changed.chmod(changed.stat().st_mode | 0o020)
    with pytest.raises(ConfigError) as refused:
        load(gateway.directory)
    assert f"({target}): writable by group or others" in " ".join(_problems(refused.value))


def test_a_configuration_file_is_a_file_of_the_directory_not_a_link(gateway: Installation) -> None:
    """What is judged is what is read: a link has one path judged and another one read."""
    path = gateway.directory / TRUSTED_POLICY_FILE
    elsewhere = gateway.directory.parent / "permissive.yaml"
    path.rename(elsewhere)
    path.symlink_to(elsewhere)
    with pytest.raises(ConfigError) as refused:
        load(gateway.directory)
    assert _problems(refused.value) == [
        "trusted-policy.yaml: (file): a symbolic link, not a file of the directory"
    ]
    # The directory itself may be reached through a link: it is judged as it was opened.
    path.unlink()
    elsewhere.rename(path)
    link = gateway.directory.parent / "link"
    link.symlink_to(gateway.directory)
    assert load(link).trusted.version == "3"


def test_something_else_in_a_files_place_is_refused_like_a_wrong_file(
    gateway: Installation,
) -> None:
    path = gateway.directory / REGISTRY_FILE
    path.unlink()
    path.mkdir()
    with pytest.raises(ConfigError) as refused:
        load(gateway.directory)
    assert _problems(refused.value) == ["registry.yaml: (file): not a regular file"]
    path.rmdir()
    os.mkfifo(path)
    with pytest.raises(ConfigError) as refused:
        load(gateway.directory)
    assert _problems(refused.value) == ["registry.yaml: (file): not a regular file"]


def test_a_missing_document_is_a_refusal_not_a_default(gateway: Installation) -> None:
    (gateway.directory / TRUSTED_POLICY_FILE).unlink()
    with pytest.raises(ConfigError) as refused:
        load(gateway.directory)
    assert _problems(refused.value) == ["trusted-policy.yaml: (file): missing or unreadable"]


# --- reloading --------------------------------------------------------------------------------


def _raise_registry(version: str) -> Callable[[dict[str, Any]], None]:
    def change(registry: dict[str, Any]) -> None:
        registry["version"] = version
        registry["models"][3]["concurrency"] = 2

    return change


def test_an_invalid_candidate_changes_nothing(gateway: Installation) -> None:
    store = gateway.store()
    before = store.current
    gateway.rewrite(REGISTRY_FILE, _duplicate)
    reload = store.reload()
    assert not reload.applied
    assert [problem.message for problem in reload.problems] == [
        "Value error, model ids must be unique"
    ]
    assert store.current is before


def test_a_version_names_one_content(gateway: Installation) -> None:
    store = gateway.store()
    gateway.rewrite(
        REGISTRY_FILE, lambda registry: registry["models"][3].update(max_sensitivity="internal")
    )
    reload = store.reload()
    assert [str(problem) for problem in reload.problems] == [
        "registry.yaml: version: this version was already used for other content; raise the version"
    ]
    kept = store.current.registry.get("kimi-coder")
    assert kept is not None and kept.max_sensitivity is Sensitivity.PUBLIC

    gateway.rewrite(REGISTRY_FILE, lambda registry: registry.update(version="2026.12.2"))
    reload = store.reload()
    assert reload.applied and reload.changed == (REGISTRY_FILE,)
    assert store.current.registry.version == "2026.12.2"


def test_spelling_is_not_content(gateway: Installation) -> None:
    store = gateway.store()
    path = gateway.directory / REGISTRY_FILE
    reordered = yaml.safe_dump(gateway.documents[REGISTRY_FILE], sort_keys=True)
    path.write_text("# reviewed 2026-12-02\n" + reordered, encoding="utf-8")
    reload = store.reload()
    assert reload.applied and reload.changed == ()


def test_a_version_means_the_same_to_a_later_router(tmp_path: Path) -> None:
    """A contract grows by optional fields. A document that does not use one keeps its digest,

    so the version log of an installation stays valid when the router is upgraded.
    """

    class LaterProjectPolicy(ProjectPolicy):
        escalation_contacts: tuple[str, ...] = ()

    written = {"contract_version": "1", "project": "infra", "version": "7", "review_from": "low"}
    today = content_digest(ProjectPolicy.parse(written))
    # The digest is part of what an installation has on disk: it does not move. It is
    # the SHA-256 of the written fields as canonical JSON, here computed by hand.
    assert today == "sha256:9af4dff3ea5160cd2c5bd88abe6866d470c5d9c1aa94bb9f0b023b020d68601d"
    assert content_digest(LaterProjectPolicy.parse(written)) == today
    # A default that is written out is the same content as one that is left out.
    assert content_digest(ProjectPolicy.parse({**written, "profiles": [], "budget": None})) == today
    assert content_digest(ProjectPolicy.parse({**written, "allowed_capabilities": []})) != today

    log = FileVersionLog(tmp_path / "state" / VERSION_LOG_FILE)
    assert log.admit([("infra:policy", "7", today)], record=True) == []
    later = content_digest(LaterProjectPolicy.parse(written))
    assert (
        FileVersionLog(tmp_path / "state" / VERSION_LOG_FILE).admit(
            [("infra:policy", "7", later)], record=True
        )
        == []
    )


def test_a_pinned_run_keeps_its_versions_and_todays_machine(gateway: Installation) -> None:
    store = gateway.store()
    first = store.current
    pins = ConfigVersions(
        router="0.1.0",
        registry=first.registry.version,
        trusted_policy=first.trusted.version,
        project_config="1",
        project_policy="1",
    )
    gateway.rewrite(REGISTRY_FILE, _raise_registry("2026.12.2"))
    gateway.rewrite(BINDINGS_FILE, lambda bindings: bindings["accounts"].pop())
    assert store.reload().changed == (REGISTRY_FILE, BINDINGS_FILE)

    pinned = store.pinned(pins)
    assert pinned is not None
    assert pinned.registry == first.registry and pinned.registry != store.current.registry
    assert pinned.bindings == store.current.bindings
    assert store.pinned(pins.model_copy(update={"registry": "never-loaded"})) is None


def test_the_version_log_outlives_the_process(gateway: Installation) -> None:
    ConfigStore(gateway.directory)
    log = gateway.state / VERSION_LOG_FILE
    assert json.loads(log.read_text())[REGISTRY_FILE]["2026.12.1"].startswith("sha256:")

    gateway.rewrite(
        TRUSTED_POLICY_FILE, lambda policy: policy["allowed_providers"].append("some-gateway")
    )
    with pytest.raises(ConfigError) as refused:
        ConfigStore(gateway.directory)
    assert "raise the version" in str(refused.value)

    gateway.rewrite(TRUSTED_POLICY_FILE, lambda policy: policy.update(version="4"))
    assert ConfigStore(gateway.directory).current.trusted.version == "4"


@pytest.mark.parametrize("content", ["{not json", "[]", '{"registry.yaml": {"2026.12.1": 5}}'])
def test_a_version_log_that_cannot_be_read_is_not_an_empty_one(
    gateway: Installation, content: str
) -> None:
    store = ConfigStore(gateway.directory)
    (gateway.state / VERSION_LOG_FILE).write_text(content, encoding="utf-8")
    assert not store.reload().applied
    with pytest.raises(ConfigError) as refused:
        ConfigStore(gateway.directory)
    assert _problems(refused.value) == [
        "config-versions.json: (file): the version log is unreadable"
    ]


def test_the_version_log_and_its_directory_are_the_routers_own(gateway: Installation) -> None:
    ConfigStore(gateway.directory)
    log = gateway.state / VERSION_LOG_FILE
    log.chmod(0o666)
    with pytest.raises(ConfigError, match=r"\(file\): writable by group or others"):
        ConfigStore(gateway.directory)
    log.chmod(0o600)
    gateway.state.chmod(0o770)
    with pytest.raises(ConfigError, match=r"\(directory\): the state directory is writable"):
        ConfigStore(gateway.directory)
    gateway.state.chmod(0o700)

    lock = gateway.state / "config-versions.lock"
    lock.chmod(0o666)
    with pytest.raises(ConfigError, match=r"\(lock\): the lock of the version log is writable"):
        ConfigStore(gateway.directory)
    lock.unlink()
    lock.symlink_to(log)
    with pytest.raises(ConfigError, match=r"\(lock\): the version log could not be locked"):
        ConfigStore(gateway.directory)
    lock.unlink()
    os.mkfifo(lock)
    with pytest.raises(
        ConfigError, match=r"\(lock\): the lock of the version log is not a regular"
    ):
        ConfigStore(gateway.directory)
    lock.unlink()

    real = gateway.state / "real.json"
    log.rename(real)
    log.symlink_to(real)
    with pytest.raises(ConfigError, match="a symbolic link"):
        ConfigStore(gateway.directory)
    # Something that is there and is no log is not "no log yet".
    log.unlink()
    log.mkdir()
    with pytest.raises(ConfigError, match=r"\(file\): not a regular file"):
        ConfigStore(gateway.directory)
    with pytest.raises(ConfigError, match=r"\(file\): not a regular file"):
        ConfigStore(gateway.directory, preview=True)


def test_two_writers_do_not_lose_each_others_record(tmp_path: Path) -> None:
    path = tmp_path / "state" / VERSION_LOG_FILE
    start = threading.Barrier(16)

    def write(number: int) -> None:
        start.wait()
        entry = (f"document-{number}", "1", f"sha256:{number}")
        assert FileVersionLog(path).admit([entry], record=True) == []

    writers = [threading.Thread(target=write, args=(number,)) for number in range(16)]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join()
    assert set(json.loads(path.read_text())) == {f"document-{number}" for number in range(16)}


def test_versions_are_recorded_together_or_not_at_all(
    gateway: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ConfigStore(gateway.directory)
    log = gateway.state / VERSION_LOG_FILE
    before = log.read_text()
    gateway.rewrite(REGISTRY_FILE, _raise_registry("2026.12.2"))
    gateway.rewrite(TRUSTED_POLICY_FILE, lambda policy: policy.update(version="4"))

    def full(*_arguments: Any, **_options: Any) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(os, "rename", full)
        reload = store.reload()
    assert [str(problem) for problem in reload.problems] == [
        "config-versions.json: (file): the version log could not be written"
    ]
    assert store.current.registry.version == "2026.12.1"
    assert log.read_text() == before
    assert sorted(path.name for path in gateway.state.iterdir()) == [
        VERSION_LOG_FILE,
        "config-versions.lock",
    ]
    assert store.reload().changed == (REGISTRY_FILE, TRUSTED_POLICY_FILE)

    # One of two versions was used before: neither is recorded.
    gateway.rewrite(REGISTRY_FILE, _raise_registry("2026.12.3"))
    gateway.rewrite(
        TRUSTED_POLICY_FILE, lambda policy: policy.update(version="3", max_sensitivity="internal")
    )
    assert not store.reload().applied
    assert "2026.12.3" not in json.loads(log.read_text())[REGISTRY_FILE]


def test_a_record_that_is_not_confirmed_on_disk_is_not_an_admission(
    gateway: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The third way a record can end: written, visible, and not known to survive a power loss."""
    store = ConfigStore(gateway.directory)
    log = gateway.state / VERSION_LOG_FILE
    gateway.rewrite(REGISTRY_FILE, _raise_registry("2026.12.2"))
    flush = os.fsync
    state = (gateway.state.stat().st_dev, gateway.state.stat().st_ino)

    def no_directory(descriptor: int) -> None:
        # The log's own directory cannot be flushed, after the log was put into it.
        status = os.fstat(descriptor)
        if (status.st_dev, status.st_ino) == state:
            raise OSError(5, "Input/output error")
        flush(descriptor)

    with monkeypatch.context() as patched:
        patched.setattr(os, "fsync", no_directory)
        reload = store.reload()
        assert [str(problem) for problem in reload.problems] == [
            "config-versions.json: (file): the version log was written and is not confirmed "
            "on disk; nothing is applied, and the versions in it are taken"
        ]
        assert store.current.registry.version == "2026.12.1"
        # The record is visible, and it says so: the version is taken.
        assert "2026.12.2" in json.loads(log.read_text())[REGISTRY_FILE]
        # While the directory cannot be confirmed, nothing else is admitted either:
        # not the same content again, and not a request for a project.
        assert not store.reload().applied
        with pytest.raises(Refused) as refused:
            _accepted(Configuration(store), gateway.principal, gateway.request())
        assert refused.value.code is ErrorCode.INVALID_CONFIGURATION

    # The same content again settles what was left open. Other content needs a new version.
    assert store.reload().changed == (REGISTRY_FILE,)
    gateway.rewrite(REGISTRY_FILE, lambda registry: registry["models"][3].update(enabled=False))
    assert "raise the version" in str(store.reload().problems[0])


def test_a_state_directory_is_confirmed_on_disk_before_anything_is_recorded_in_it(
    gateway: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A log is no more durable than the entry of the directory it is in."""
    assert not gateway.state.exists()
    flush = os.fsync
    flushed: list[tuple[int, int]] = []
    failing: list[tuple[int, int]] = []

    def identity(path: Path) -> tuple[int, int]:
        status = path.stat()
        return status.st_dev, status.st_ino

    def recording(descriptor: int) -> None:
        status = os.fstat(descriptor)
        if stat.S_ISDIR(status.st_mode):
            if (status.st_dev, status.st_ino) in failing:
                raise OSError(5, "Input/output error")
            flushed.append((status.st_dev, status.st_ino))
        flush(descriptor)

    monkeypatch.setattr(os, "fsync", recording)
    above = identity(gateway.state.parent)

    # The first attempt makes the directory and cannot confirm its entry:
    # nothing is recorded, and the router does not start.
    failing.append(above)
    with pytest.raises(ConfigError) as refused:
        ConfigStore(gateway.directory)
    assert _problems(refused.value) == [
        "config-versions.json: (directory): the state directory is not confirmed on disk; "
        "nothing is recorded"
    ]
    assert gateway.state.is_dir() and not (gateway.state / VERSION_LOG_FILE).exists()
    assert flushed == []

    # The next one finds the directory there and confirms it all the same,
    # before the log is written: first the directory above, then the log's own.
    failing.clear()
    store = ConfigStore(gateway.directory)
    assert flushed == [above, identity(gateway.state)]
    assert stat.S_IMODE(gateway.state.stat().st_mode) == 0o700
    # So does every later record, whoever made the directory and whenever.
    flushed.clear()
    gateway.rewrite(REGISTRY_FILE, _raise_registry("2026.12.2"))
    assert store.reload().applied
    assert flushed == [above, identity(gateway.state)]

    # The directory above is the one above what was opened, wherever a link led.
    elsewhere = gateway.state.parent / "elsewhere" / "state"
    elsewhere.parent.mkdir()
    gateway.state.rename(elsewhere)
    gateway.state.symlink_to(elsewhere)
    flushed.clear()
    gateway.rewrite(REGISTRY_FILE, _raise_registry("2026.12.3"))
    assert store.reload().applied
    assert flushed == [identity(elsewhere.parent), identity(elsewhere)]


def test_the_router_makes_the_state_directory_and_nothing_above_it(gateway: Installation) -> None:
    """What lies above the state directory is the operator's, as the router found it."""
    nested = gateway.state / "router" / "v1"
    gateway.rewrite(BINDINGS_FILE, lambda bindings: bindings.update(state_dir=str(nested)))
    with pytest.raises(ConfigError) as refused:
        ConfigStore(gateway.directory)
    assert _problems(refused.value) == [
        "config-versions.json: (directory): the directory above the state directory does not "
        "exist; the router makes the state directory and nothing above it"
    ]
    assert not gateway.state.exists()
    # A look at a configuration makes nothing at all.
    ConfigStore(gateway.directory, preview=True)
    assert not gateway.state.exists()
    nested.parent.mkdir(parents=True)
    assert ConfigStore(gateway.directory).current.registry.version == "2026.12.1"
    assert (nested / VERSION_LOG_FILE).is_file()


@pytest.mark.parametrize("which", ["state", "configuration"])
def test_a_directory_that_cannot_be_judged_is_a_refusal_not_a_crash(
    gateway: Installation, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    """An I/O error on a directory that was opened is a problem of the configuration."""
    store = ConfigStore(gateway.directory)
    gateway.rewrite(REGISTRY_FILE, _raise_registry("2026.12.2"))
    target = gateway.state if which == "state" else gateway.directory
    broken = (target.stat().st_dev, target.stat().st_ino)
    judge = os.fstat

    def failing(descriptor: int) -> os.stat_result:
        status = os.stat(descriptor)
        if (status.st_dev, status.st_ino) == broken:
            raise OSError(5, "Input/output error")
        return judge(descriptor)

    with monkeypatch.context() as patched:
        patched.setattr(os, "fstat", failing)
        reload = store.reload()
        with pytest.raises(ConfigError):
            ConfigStore(gateway.directory)
    assert not reload.applied and store.current.registry.version == "2026.12.1"
    assert [str(problem) for problem in reload.problems] == (
        ["config-versions.json: (directory): the state directory is unreadable"]
        if which == "state"
        else [
            f"{name}: (file): missing or unreadable"
            for name in (REGISTRY_FILE, TRUSTED_POLICY_FILE, BINDINGS_FILE)
        ]
    )
    assert store.reload().changed == (REGISTRY_FILE,)


def test_a_log_that_cannot_be_locked_is_a_refusal_not_a_crash(
    gateway: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ConfigStore(gateway.directory)
    gateway.rewrite(REGISTRY_FILE, _raise_registry("2026.12.2"))

    def busy(*_arguments: Any) -> None:
        raise OSError(37, "No locks available")

    with monkeypatch.context() as patched:
        patched.setattr(fcntl, "flock", busy)
        reload = store.reload()
    assert [str(problem) for problem in reload.problems] == [
        "config-versions.json: (lock): the version log could not be locked"
    ]
    assert (
        "2026.12.2" not in json.loads((gateway.state / VERSION_LOG_FILE).read_text())[REGISTRY_FILE]
    )
    assert store.reload().applied


def test_a_log_whose_new_file_cannot_be_named_is_a_refusal_not_a_crash(
    gateway: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The name of the file the log is written to comes from the system's randomness."""
    store = ConfigStore(gateway.directory)
    log = gateway.state / VERSION_LOG_FILE
    before = log.read_text()
    gateway.rewrite(REGISTRY_FILE, _raise_registry("2026.12.2"))

    def dry(*_arguments: Any) -> str:
        raise OSError(5, "Input/output error")

    with monkeypatch.context() as patched:
        patched.setattr(secrets, "token_hex", dry)
        reload = store.reload()
    assert [str(problem) for problem in reload.problems] == [
        "config-versions.json: (file): the version log could not be written"
    ]
    assert store.current.registry.version == "2026.12.1"
    assert log.read_text() == before
    assert store.reload().applied


def test_the_state_directory_does_not_move_under_a_running_router(gateway: Installation) -> None:
    store = ConfigStore(gateway.directory)
    elsewhere = str(gateway.state.parent / "elsewhere")
    gateway.rewrite(BINDINGS_FILE, lambda bindings: bindings.update(state_dir=elsewhere))
    gateway.rewrite(REGISTRY_FILE, _raise_registry("2026.12.2"))
    reload = store.reload()
    assert [(problem.document, problem.where) for problem in reload.problems] == [
        (BINDINGS_FILE, "state_dir")
    ]
    assert store.current.bindings.state_dir == str(gateway.state)
    assert not Path(elsewhere).exists()
    assert (
        "2026.12.2" not in json.loads((gateway.state / VERSION_LOG_FILE).read_text())[REGISTRY_FILE]
    )


def test_checking_a_candidate_does_not_give_its_version_a_meaning(gateway: Installation) -> None:
    ConfigStore(gateway.directory)
    log = gateway.state / VERSION_LOG_FILE
    before = log.read_text(encoding="utf-8")
    gateway.rewrite(REGISTRY_FILE, _raise_registry("2026.12.2"))
    assert ConfigStore(gateway.directory, preview=True).current.registry.version == "2026.12.2"
    assert log.read_text(encoding="utf-8") == before


# --- what a repository says about itself ----------------------------------------------------------


def test_a_run_is_pinned_to_what_was_committed(gateway: Installation) -> None:
    revision = _git(gateway.repository, "rev-parse", "HEAD")
    # The worktree asks for more than was committed. A worktree is not asked.
    widened = {**_fixture("ProjectPolicy", "infra-inherit.yaml"), "version": "9"}
    _write(gateway.repository / POLICY_FILE, widened)
    (gateway.repository / PROJECT_FILE).unlink()

    run = gateway.configuration().pin(gateway.principal, gateway.request())
    assert run.workspace.model_dump() == {
        "repository": "infra-live",
        "root": str(gateway.repository),
        "base_revision": revision,
    }
    assert run.versions.model_dump(exclude={"client_bundle"}) == {
        "router": "0.1.0",
        "registry": "2026.12.1",
        "trusted_policy": "3",
        "project_config": "1",
        "project_policy": "1",
    }
    assert run.policy.max_sensitivity is Sensitivity.INTERNAL
    assert run.policy.allowed_manufacturers == ("anthropic", "openai")


def _policy(**changes: Any) -> dict[str, Any]:
    return {**_fixture("ProjectPolicy", "infra-narrowing.yaml"), "version": "2", **changes}


@pytest.mark.parametrize(
    ("policy", "message"),
    [
        (_policy(allowed_providers=["anthropic", "some-gateway"]), "allowed_providers"),
        (_policy(tenant="globex"), "Extra inputs are not permitted"),
        (_policy(credentials=["vault:kv/prod#token"]), "Extra inputs are not permitted"),
        (
            _policy(
                risk_floors=[
                    {"id": "destructive-iac", "min_risk": "low", "reason": "x", "paths": ["**"]}
                ]
            ),
            "risk floor ids repeat or replace a trusted floor",
        ),
        (
            _policy(profiles=[{"profile": "reviewer", "capabilities": ["read-repo", "terraform"]}]),
            "profiles.reviewer: item 2 is outside the ceiling",
        ),
        (
            _policy(
                allowed_capabilities=["read-repo"],
                profiles=[{"profile": "worker", "capabilities": ["read-repo", "edit-files"]}],
            ),
            "profiles.worker: item 2 is outside the ceiling",
        ),
        (_policy(max_sensitivity="restricted"), "max_sensitivity"),
        (_policy(project="payroll"), "names another project than 'infra', bound here"),
    ],
)
def test_a_project_cannot_give_itself_more(
    gateway: Installation, policy: dict[str, Any], message: str
) -> None:
    _commit(gateway.repository, {POLICY_FILE: policy})
    refused = _refused(gateway)
    assert refused.code is ErrorCode.INVALID_CONFIGURATION
    assert message in " ".join(str(problem) for problem in refused.problems)


def test_a_repository_that_says_nothing_has_not_opted_in(gateway: Installation) -> None:
    (gateway.repository / POLICY_FILE).unlink()
    _commit(gateway.repository, {})
    refused = _refused(gateway)
    assert refused.code is ErrorCode.INVALID_CONFIGURATION
    assert [str(problem) for problem in refused.problems] == [
        ".agent-router/policy.yaml: (file): not committed at the pinned revision"
    ]


def test_a_policy_is_a_file_that_was_committed_not_a_link(gateway: Installation) -> None:
    elsewhere = gateway.repository.parent / "permissive.yaml"
    _write(elsewhere, _fixture("ProjectPolicy", "infra-inherit.yaml"))
    (gateway.repository / POLICY_FILE).unlink()
    (gateway.repository / POLICY_FILE).symlink_to(elsewhere)
    _commit(gateway.repository, {})
    refused = _refused(gateway)
    assert [str(problem) for problem in refused.problems] == [
        ".agent-router/policy.yaml: (file): the path is not a regular file in that commit"
    ]


def test_a_replacement_ref_does_not_change_what_was_committed(gateway: Installation) -> None:
    """A worker shares the object store of its workspace. It cannot swap the policy of a commit."""
    repository = gateway.repository
    revision = _git(repository, "rev-parse", "HEAD")
    committed = _git(repository, "rev-parse", f"{revision}:{POLICY_FILE}")
    wide = repository.parent / "wide.yaml"
    _write(wide, _fixture("ProjectPolicy", "infra-inherit.yaml"))
    _git(repository, "replace", committed, _git(repository, "hash-object", "-w", str(wide)))
    # git itself now answers with the other file for the same commit.
    assert _git(repository, "show", f"{revision}:{POLICY_FILE}") == wide.read_text().strip()

    run = gateway.configuration().pin(gateway.principal, gateway.request())
    assert run.workspace.base_revision == revision
    assert run.policy.max_sensitivity is Sensitivity.INTERNAL
    assert run.definition.policy == ProjectPolicy.parse(
        _fixture("ProjectPolicy", "infra-narrowing.yaml")
    )


def test_looking_at_a_project_does_not_give_its_version_a_meaning(gateway: Installation) -> None:
    """A policy can be amended under one version until a run was pinned to it."""
    configuration = gateway.configuration()

    def look(*, record: bool) -> RunConfiguration:
        run = configuration.authorize(
            gateway.principal,
            project="infra",
            mode=Mode.EXECUTE,
            cwd=str(gateway.repository),
            record=record,
        )
        if record:
            configuration.keep(run)  # a run is made of it
        return run

    draft = _policy(review_from="medium")
    _commit(gateway.repository, {POLICY_FILE: draft})
    assert look(record=False).versions.project_policy == "2"
    _commit(gateway.repository, {POLICY_FILE: {**draft, "review_from": "low"}})
    assert look(record=True).versions.project_policy == "2"
    _commit(gateway.repository, {POLICY_FILE: draft})
    for record in (False, True):
        with pytest.raises(Refused) as refused:
            look(record=record)
        assert refused.value.code is ErrorCode.INVALID_CONFIGURATION


def test_a_refused_request_gives_no_version_a_meaning(gateway: Installation) -> None:
    configuration = gateway.configuration()
    planning = _policy(allowed_modes=["plan"])
    _commit(gateway.repository, {POLICY_FILE: planning})
    with pytest.raises(Refused) as refused:
        configuration.pin(gateway.principal, gateway.request())
    assert refused.value.code is ErrorCode.MODE_NOT_ALLOWED
    # Nobody ran under that policy, so it can still be amended under its version.
    _commit(gateway.repository, {POLICY_FILE: {**planning, "review_from": "medium"}})
    run = configuration.pin(gateway.principal, gateway.request("plan-jira.json"))
    assert run.versions.project_policy == "2"


def test_a_workspace_is_a_repository_its_project_defines(gateway: Installation) -> None:
    gateway.rewrite(
        BINDINGS_FILE,
        lambda bindings: bindings["projects"][0]["workspaces"][0].update(
            repository="infra-renamed"
        ),
    )
    refused = _refused(gateway)
    assert refused.code is ErrorCode.INVALID_CONFIGURATION
    assert [str(problem) for problem in refused.problems] == [
        ".agent-router/project.yaml: repositories: does not define repository 'infra-renamed', "
        "which the workspace is bound as"
    ]


@pytest.mark.parametrize(
    "guard",
    [{"GIT_ALLOW_PROTOCOL": ""}, {"GIT_NO_LAZY_FETCH": "1"}, git_reader._NO_TRANSPORT],
    ids=["no transport is allowed", "lazy fetching is off", "both"],
)
def test_reading_a_project_contacts_nobody(
    gateway: Installation, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guard: dict[str, str]
) -> None:
    """A partial clone fetches a missing file from its remote when asked for it. Not here.

    Either of the two guards is enough, also in a repository whose own
    configuration allows its remote's protocol outright.
    """
    monkeypatch.setattr(git_reader, "_NO_TRANSPORT", guard)
    _git(gateway.repository, "config", "uploadpack.allowFilter", "true")
    partial = tmp_path / "partial"
    subprocess.run(
        [
            "git",
            "clone",
            "-q",
            "--no-checkout",
            "--filter=blob:none",
            f"file://{gateway.repository}",
            str(partial),
        ],
        check=True,
        capture_output=True,
    )
    _git(partial, "config", "protocol.file.allow", "always")
    _git(partial, "config", "protocol.allow", "always")

    def missing() -> int:
        listed = _git(partial, "rev-list", "--objects", "--missing=print", "HEAD")
        return sum(line.startswith("?") for line in listed.splitlines())

    absent = missing()
    assert absent >= 2
    gateway.rewrite(
        BINDINGS_FILE,
        lambda bindings: bindings["projects"][0]["workspaces"][0].update(path=str(partial)),
    )
    refused = _refused(gateway, workspace={"cwd": str(partial)})
    assert refused.code is ErrorCode.INVALID_CONFIGURATION
    assert {(problem.document, problem.where) for problem in refused.problems} == {
        (PROJECT_FILE, "(file)"),
        (POLICY_FILE, "(file)"),
    }
    assert missing() == absent
    # The same clone without a guard would have fetched: the test tests something.
    monkeypatch.setattr(git_reader, "_NO_TRANSPORT", {})
    assert gateway.configuration().pin(
        gateway.principal, gateway.request(workspace={"cwd": str(partial)})
    )
    assert missing() < absent


def test_a_project_version_names_one_content_too(gateway: Installation) -> None:
    configuration = gateway.configuration()
    _accepted(configuration, gateway.principal, gateway.request())
    quiet = {**_fixture("ProjectPolicy", "infra-narrowing.yaml"), "review_from": "medium"}
    _commit(gateway.repository, {POLICY_FILE: quiet})
    with pytest.raises(Refused) as refused:
        _accepted(configuration, gateway.principal, gateway.request())
    assert "raise the version" in str(refused.value.problems[0])

    _commit(gateway.repository, {POLICY_FILE: {**quiet, "version": "2"}})
    assert (
        _accepted(configuration, gateway.principal, gateway.request()).versions.project_policy
        == "2"
    )


def test_a_version_conflict_of_a_project_does_not_repeat_its_version(
    gateway: Installation, capsys: pytest.CaptureFixture[str]
) -> None:
    """The version of a repository's document is a value somebody else wrote, like any other."""
    files = _project_files()
    files[POLICY_FILE]["version"] = f"{CANARY}-1"
    _commit(gateway.repository, files)
    configuration = Configuration(ConfigStore(gateway.directory))
    _accepted(configuration, gateway.principal, gateway.request())

    files[POLICY_FILE]["review_from"] = "medium"
    _commit(gateway.repository, files)
    said = "version: this version was already used for other content; raise the version"
    with pytest.raises(Refused) as refused:
        _accepted(configuration, gateway.principal, gateway.request())
    assert [str(problem) for problem in refused.value.problems] == [f"infra:{POLICY_FILE}: {said}"]

    # The same through the command, which reads the log the router wrote.
    arguments = ["config", "project", "infra", "--dir", str(gateway.directory)]
    assert cli.main([*arguments, "--workspace", str(gateway.repository)]) == 1
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert said in output and CANARY not in output


# --- who may select what ------------------------------------------------------------------------


def test_every_way_of_not_being_allowed_gets_one_answer(gateway: Installation) -> None:
    configuration = gateway.configuration()
    mallory = Principal(id="mallory", tenant="acme", auth="local_process")
    elsewhere = Principal(id="alice", tenant="globex", auth="local_process")
    bob = Principal(id="bob", tenant="acme", auth="local_process")  # granted, not on this machine
    answers = set()
    for principal, project in (
        (mallory, "infra"),
        (elsewhere, "infra"),
        (bob, "infra"),
        (gateway.principal, "payroll"),
    ):
        with pytest.raises(Refused) as refused:
            configuration.pin(principal, gateway.request(project=project))
        answers.add((refused.value.code, str(refused.value)))
    assert answers == {
        (ErrorCode.PROJECT_NOT_AUTHORIZED, "the project is not available to this caller")
    }


def test_the_workspace_is_the_repository_that_really_contains_the_directory(
    gateway: Installation, tmp_path: Path
) -> None:
    configuration = gateway.configuration()
    inside = gateway.repository / "modules" / "network"
    inside.mkdir(parents=True)
    run = configuration.pin(gateway.principal, gateway.request(workspace={"cwd": str(inside)}))
    assert run.workspace.root == str(gateway.repository)

    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q", "-b", "master")
    _commit(other, _project_files("infra-inherit.yaml"))
    nested = gateway.repository / "vendor" / "nested"
    nested.mkdir(parents=True)
    _git(nested, "init", "-q", "-b", "master")
    _commit(nested, _project_files("infra-inherit.yaml"))
    link = gateway.repository / "link"
    link.symlink_to(other)
    # A repository that calls the bound workspace its own work tree.
    pretender = tmp_path / "pretender"
    pretender.mkdir()
    _git(pretender, "init", "-q", "-b", "master")
    _git(pretender, "config", "core.worktree", str(gateway.repository))

    for cwd in (other, nested, link, pretender, tmp_path, tmp_path / "missing"):
        with pytest.raises(Refused) as refused:
            configuration.pin(gateway.principal, gateway.request(workspace={"cwd": str(cwd)}))
        assert refused.value.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED, cwd
    assert toplevel(str(pretender)) is None
    with pytest.raises(Refused) as refused:
        configuration.pin(
            gateway.principal,
            gateway.request(workspace={"cwd": str(gateway.repository), "repository": "other"}),
        )
    assert refused.value.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED


def test_a_working_directory_that_is_gone_is_a_workspace_that_is_not_there(
    gateway: Installation,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A relative path is read against the process's directory, and that can be removed."""
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    with pytest.raises(FileNotFoundError):
        os.getcwd()

    assert toplevel(".") is None and toplevel("work/infra-live") is None
    with pytest.raises(Refused) as refused:
        gateway.configuration().authorize(
            gateway.principal, project="infra", mode=Mode.EXECUTE, cwd="."
        )
    assert refused.value.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    # The command's default workspace is the directory it was started in.
    assert cli.main(["config", "project", "infra", "--dir", str(gateway.directory)]) == 1
    assert "refused: workspace_not_authorized" in capsys.readouterr().out


def test_a_project_can_keep_itself_to_planning(gateway: Installation) -> None:
    _commit(gateway.repository, {POLICY_FILE: _policy(allowed_modes=["plan"])})
    assert _refused(gateway).code is ErrorCode.MODE_NOT_ALLOWED
    run = gateway.configuration().pin(gateway.principal, gateway.request("plan-jira.json"))
    assert run.policy.allowed_modes == (Mode.PLAN,)


# --- who may see the data ---------------------------------------------------------------------


def test_policy_decides_who_may_see_the_data(gateway: Installation) -> None:
    run = gateway.configuration().pin(gateway.principal, gateway.request())
    eligibility = run.eligibility(Sensitivity.INTERNAL, INTERACTIVE)
    assert eligibility.policy_version == "3/1"
    assert eligibility.eligible_models == ("claude-sonnet", "claude-haiku", "gpt-codex")
    assert {excluded.model: excluded.reason for excluded in eligibility.excluded} == {
        "kimi-coder": "manufacturer",
        "gemini-cli": "disabled",
    }
    unattended = run.eligibility(Sensitivity.INTERNAL, UseMode.UNATTENDED)
    assert unattended.eligible_models == ()
    assert {excluded.reason for excluded in unattended.excluded} == {
        "use_mode",
        "manufacturer",
        "disabled",
    }


def test_eligibility_wins_over_cost(gateway: Installation) -> None:
    """The only model that costs next to nothing is not allowed. Then nothing runs on it."""

    def nearly_free(registry: dict[str, Any]) -> None:
        kimi = registry["models"][3]
        kimi["cost"] = {"kind": "metered", "input_usd_per_mtok": "0", "output_usd_per_mtok": "0"}
        kimi["max_sensitivity"] = "restricted"
        for index in (0, 1, 2):
            registry["models"][index]["enabled"] = False

    gateway.rewrite(REGISTRY_FILE, nearly_free)
    run = gateway.configuration().pin(gateway.principal, gateway.request())
    eligibility = run.eligibility(Sensitivity.PUBLIC, INTERACTIVE)
    assert eligibility.eligible_models == ()
    assert run.exclusion("kimi-coder", Sensitivity.PUBLIC, INTERACTIVE) == "manufacturer"


def test_data_above_the_projects_ceiling_is_for_no_model(gateway: Installation) -> None:
    run = gateway.configuration().pin(gateway.principal, gateway.request())
    assert run.policy.max_sensitivity is Sensitivity.INTERNAL
    confidential = run.eligibility(Sensitivity.CONFIDENTIAL, INTERACTIVE)
    assert confidential.eligible_models == ()
    assert run.exclusion("claude-sonnet", Sensitivity.CONFIDENTIAL, INTERACTIVE) == "sensitivity"


def test_a_fallback_is_asked_about_like_the_first_choice(gateway: Installation) -> None:
    run = gateway.configuration().pin(gateway.principal, gateway.request())
    assert run.exclusion("gpt-codex", Sensitivity.INTERNAL, INTERACTIVE) is None
    assert run.exclusion("kimi-coder", Sensitivity.INTERNAL, INTERACTIVE) == "manufacturer"
    assert run.exclusion("no-such-model", Sensitivity.PUBLIC, INTERACTIVE) == "disabled"


def test_a_fallback_is_asked_on_the_machine_as_it_is_now(gateway: Installation) -> None:
    store = gateway.store()
    configuration = Configuration(store)
    run = configuration.pin(gateway.principal, gateway.request())
    gateway.rewrite(REGISTRY_FILE, _raise_registry("2026.12.2"))
    gateway.rewrite(BINDINGS_FILE, lambda bindings: bindings["accounts"].pop())
    assert store.reload().applied

    now = configuration.refresh(run)
    assert now is not None
    assert now.versions == run.versions and now.snapshot.registry == run.snapshot.registry
    assert run.exclusion("gpt-codex", Sensitivity.INTERNAL, INTERACTIVE) is None
    assert now.exclusion("gpt-codex", Sensitivity.INTERNAL, INTERACTIVE) == "account"
    # A process that never loaded the pinned versions has nothing to ask.
    assert Configuration(gateway.store()).refresh(run) is None


def test_what_the_operator_withdrew_since_holds_for_a_running_run(gateway: Installation) -> None:
    """A run keeps its pins for what it may do at most. A restriction made since holds at once."""
    inherit = {**_fixture("ProjectPolicy", "infra-inherit.yaml"), "version": "2"}
    _commit(gateway.repository, {POLICY_FILE: inherit})
    store = gateway.store()
    configuration = Configuration(store)
    run = configuration.pin(gateway.principal, gateway.request())
    everybody = ("claude-sonnet", "claude-haiku", "gpt-codex", "kimi-coder")
    assert run.eligibility(Sensitivity.PUBLIC, INTERACTIVE).eligible_models == everybody

    def withdraw(registry: dict[str, Any]) -> None:
        registry["version"] = "2026.12.2"
        models = registry["models"]
        models[0]["enabled"] = False  # claude-sonnet: switched off
        models[1]["model"] = "another-model"  # claude-haiku: the ID names something else now
        models[3]["use_modes"][0] = {"mode": "personal_interactive", "status": "prohibited"}

    def tighten(policy: dict[str, Any]) -> None:
        policy["version"] = "4"
        policy["allowed_manufacturers"].remove("openai")
        policy["allowed_providers"].remove("openai")

    gateway.rewrite(REGISTRY_FILE, withdraw)
    gateway.rewrite(TRUSTED_POLICY_FILE, tighten)
    assert store.reload().applied

    now = configuration.refresh(run)
    assert now is not None and now.versions == run.versions
    eligibility = now.eligibility(Sensitivity.PUBLIC, INTERACTIVE)
    assert eligibility.eligible_models == ()
    assert {excluded.model: excluded.reason for excluded in eligibility.excluded} == {
        "claude-sonnet": "disabled",
        "claude-haiku": "disabled",
        "gpt-codex": "manufacturer",
        "kimi-coder": "use_mode",
        "gemini-cli": "disabled",
    }
    # Unattended use of the API model was not withdrawn, and the pins alone say what they said.
    assert now.exclusion("kimi-coder", Sensitivity.PUBLIC, UseMode.UNATTENDED) is None
    assert run.eligibility(Sensitivity.PUBLIC, INTERACTIVE).eligible_models == everybody


def test_what_the_operator_took_from_the_policy_since_is_gone_for_a_running_run(
    gateway: Installation,
) -> None:
    """Not only models: what a role may be given, what may be read, spent and left unreviewed."""
    store = gateway.store()
    configuration = Configuration(store)
    run = configuration.pin(gateway.principal, gateway.request())
    assert run.policy.capabilities_of("reviewer") == ("read-repo",)
    assert run.policy.capabilities_of("worker") == ("read-repo", "edit-files", "terraform")

    def tighten(policy: dict[str, Any]) -> None:
        policy["version"] = "4"
        policy["profiles"][1]["capabilities"] = []  # reviewer
        policy["allowed_capabilities"] = ["read-repo", "edit-files", "monitoring-read", "kubectl"]
        policy["profiles"][2]["capabilities"] = ["read-repo", "edit-files", "kubectl"]
        policy["grants"][0]["jira_projects"] = []
        policy["grants"][0]["openviking_roots"] = ["viking://resources/acme/runbooks/"]
        policy["max_sensitivity"] = "public"
        policy["budget"] = {"max_cost_usd": "2.50", "max_agent_runs": 20, "max_parallel": 1}
        policy["limits"]["max_retries"] = 0
        policy["review_from"] = "low"
        policy["human_approval_from"] = "medium"
        policy["risk_floors"][0].update(min_risk="critical", keywords=["destroy"])
        policy["risk_floors"].append(
            {"id": "dns", "min_risk": "high", "reason": "DNS", "paths": ["dns/**"]}
        )

    gateway.rewrite(TRUSTED_POLICY_FILE, tighten)
    assert store.reload().applied
    now = configuration.refresh(run)
    assert now is not None

    # What the run was accepted under is still what its versions name. What it
    # goes on under is another policy, named after the version that restricted it.
    assert now.versions == run.versions and now.accepted == run.policy == run.accepted
    assert (run.policy.version, now.policy.version) == ("3/1", "3/1/4")
    assert now.eligibility(Sensitivity.PUBLIC, INTERACTIVE).policy_version == "3/1/4"
    # What it may do now is the part both allow, and the stricter of every number.
    policy = now.policy
    assert policy.capabilities_of("reviewer") == ()
    assert policy.capabilities_of("worker") == (
        "read-repo",
        "edit-files",
    )  # no terraform, no kubectl
    assert policy.allowed_capabilities == ("read-repo", "edit-files", "monitoring-read")
    assert policy.jira_projects == ()
    # The grant was narrowed to a part of what the project read: that part is left.
    assert policy.openviking_roots == ("viking://resources/acme/runbooks/",)
    within = policy.model_copy(update={"max_sensitivity": Sensitivity.INTERNAL})
    assert source_allowed(within, "openviking", "viking://resources/acme/runbooks/dns.md")
    assert not source_allowed(within, "openviking", "viking://resources/acme/finance/q3.md")
    # The ceiling went below what the operator says the sources hold: none of it is read.
    assert policy.source_sensitivity is Sensitivity.INTERNAL
    assert not source_allowed(policy, "openviking", "viking://resources/acme/runbooks/dns.md")
    assert policy.max_sensitivity is Sensitivity.PUBLIC
    assert (
        policy.budget.max_cost_usd,
        policy.budget.max_agent_runs,
        policy.budget.max_parallel,
    ) == (
        2.5,
        14,
        1,
    )
    assert policy.limits.max_retries == 0
    assert (policy.review_from, policy.human_approval_from) == (RiskLevel.LOW, RiskLevel.MEDIUM)
    # The accepted floors stay as they were. The rule the operator changed and
    # the one that was added stand beside them, as rules of version 4.
    assert policy.risk_floors == run.accepted.risk_floors
    assert [(rule.id, revision) for rule, revision in policy.floors()] == [
        ("destructive-iac", None),
        ("identity-and-secrets", None),
        ("ci-and-policy", None),
        ("network-edge", None),
        ("destructive-iac", "4"),
        ("dns", "4"),
    ]
    changed = policy.later_floors[0]
    assert (changed.min_risk, changed.keywords) == (RiskLevel.CRITICAL, ("destroy",))
    # Data the project may no longer hold is for no model.
    assert now.eligibility(Sensitivity.INTERNAL, INTERACTIVE).eligible_models == ()

    # A ceiling that was raised since gives a running run nothing.
    def loosen(policy: dict[str, Any]) -> None:
        policy.update(_fixture("TrustedPolicy", "acme.yaml"))
        policy["version"] = "5"
        policy["budget"]["max_cost_usd"] = "500"
        policy["profiles"][1]["capabilities"] = ["read-repo", "monitoring-read", "terraform"]
        policy["risk_floors"] = policy["risk_floors"][1:]

    gateway.rewrite(TRUSTED_POLICY_FILE, loosen)
    assert store.reload().applied
    again = configuration.refresh(run)
    assert again is not None and again.policy == run.accepted
    # Version 5 takes nothing from the run: it is under its accepted policy again.
    assert again.policy.version == "3/1"

    # What the run recorded under version 4 names the policy it was decided
    # under, and that policy is the same one now that other documents are in force.
    assert configuration.policy_named(again, "3/1/4") == now.policy
    assert configuration.policy_named(again, "3/1") == run.accepted
    # No record of this run has any of these names.
    for name in ("3/1/5", "3/1/9", "4/1", "3/2/4"):
        assert configuration.policy_named(again, name) is None
    # Another process never loaded version 4. The ledger keeps what a record names.
    assert Configuration(gateway.store()).policy_named(again, "3/1/4") is None


def test_what_the_operator_took_from_the_registry_since_is_gone_for_a_running_run(
    gateway: Installation,
) -> None:
    """Qualification, the steps a fallback may take and what a step costs are asked of today too."""
    store = gateway.store()
    configuration = Configuration(store)
    run = configuration.pin(gateway.principal, gateway.request())
    asked = {"sensitivity": Sensitivity.INTERNAL, "use_mode": INTERACTIVE}
    writing = (Role.IMPLEMENTER, RiskLevel.HIGH)
    assert (
        run.dispatch_refusal("claude-sonnet", Role.IMPLEMENTER, risk=RiskLevel.HIGH, **asked)
        is None
    )
    assert (
        run.dispatch_refusal(
            "gpt-codex", Role.IMPLEMENTER, risk=RiskLevel.HIGH, replaces="claude-sonnet", **asked
        )
        is None
    )

    def withdraw(registry: dict[str, Any]) -> None:
        registry["version"] = "2026.12.2"
        sonnet, _haiku, codex, kimi = registry["models"][:4]
        sonnet["qualifications"][1]["max_risk"] = "medium"  # implementer
        sonnet["fallback"] = []
        codex["fallback"] = []
        kimi["cost"] = {"kind": "unknown"}

    gateway.rewrite(REGISTRY_FILE, withdraw)
    assert store.reload().applied
    now = configuration.refresh(run)
    assert now is not None

    assert run.qualified("claude-sonnet", *writing) and not now.qualified("claude-sonnet", *writing)
    assert now.qualified("claude-sonnet", Role.IMPLEMENTER, RiskLevel.MEDIUM)
    assert now.dispatch_refusal(
        "claude-sonnet", Role.IMPLEMENTER, risk=RiskLevel.HIGH, **asked
    ) == ("qualification")
    assert run.may_replace("claude-sonnet", "gpt-codex")
    assert not now.may_replace("claude-sonnet", "gpt-codex")
    assert (
        now.dispatch_refusal(
            "gpt-codex", Role.IMPLEMENTER, risk=RiskLevel.HIGH, replaces="claude-sonnet", **asked
        )
        == "fallback"
    )
    # A retry on the same model is no fallback and needs no edge.
    assert (
        now.dispatch_refusal(
            "gpt-codex", Role.IMPLEMENTER, risk=RiskLevel.HIGH, replaces="gpt-codex", **asked
        )
        is None
    )


@dataclass(frozen=True)
class Told:
    """A run of an installation's own pin, with the records a journey tells of."""

    store: ConfigStore
    configuration: Configuration
    run: RunConfiguration
    result: TaskResult
    candidate: Candidate
    #: The request, the identity, the context and the changed paths, as the gate is given them.
    records: dict[str, Any]


def _told(gateway: Installation, name: str = "execute-accepted") -> Told:
    """A journey as a run of this installation: pinned here and identified by a ledger.

    The identity is the one a ledger records for the pin, so the workspace, the
    commit and the versions are the pin's own. The context and the result are
    the journey's, moved to that run: its ID, the commit it starts from and the
    request as this machine sends it.
    """
    manifest = dict(harness.journeys(ROOT))[name]
    journey = harness.load_journey(ROOT, manifest)
    request = gateway.request(Path(manifest["request"]).name)
    store = gateway.store()
    configuration = Configuration(store)
    run = configuration.pin(gateway.principal, request)
    ledger = ReferenceStore(run.authority(), run.versions, toplevel, timedelta(days=7))
    accepted = ledger.open().submit(Caller(gateway.principal), request, NOW)
    identity = ledger._state.runs[accepted.run_id].identity
    assert (identity.workspace, identity.config_versions) == (run.workspace, run.versions)
    moved = {
        journey.identity.run_id: identity.run_id,
        journey.identity.workspace.base_revision: identity.workspace.base_revision,
        journey.identity.request_fingerprint: identity.request_fingerprint,
    }

    def move(document: Any) -> Any:
        text = document.model_dump_json()
        for before, after in moved.items():
            text = text.replace(before, after)
        return type(document).parse(json.loads(text))

    result = move(journey.result)
    candidate = result.candidate()
    assert candidate is not None
    records = {
        "request": request,
        "identity": identity,
        "context": move(journey.context),
        "changed_paths": journey.changed_paths,
    }
    return Told(store, configuration, run, result, candidate, records)


def test_a_gate_decision_can_be_made_again_from_what_it_names(gateway: Installation) -> None:
    """The gate decides by the run as it is now, and says what that was.

    The inputs come from the refreshed run: its pins, the policy in force, the
    operator's registry and the machine's logins of the moment, and how
    sensitive the run's data is. What of that is in no pin the decision names,
    and from what it names the same inputs are put together again whatever the
    operator and the machine have changed since.
    """
    told = _told(gateway)
    store, configuration, candidate, records = (
        told.store,
        told.configuration,
        told.candidate,
        told.records,
    )
    run = configuration.refresh(told.run)
    assert run is not None
    inputs = run.gate_inputs(**records)
    # The registry lists one model nobody has a login for here. The run did not use it.
    assert (inputs.sensitivity, inputs.accepted, inputs.unbound) == (
        Sensitivity.INTERNAL,
        None,
        {"gemini-cli"},
    )
    first = decide(candidate, inputs)
    assert first == told.result.gate and first.decision == "accepted"

    # The operator lowers what the reviewer is qualified for, and the machine
    # loses the login the patch was written on.
    def withdraw(registry: dict[str, Any]) -> None:
        registry["version"] = "2026.12.2"
        reviewer = next(
            q for q in registry["models"][0]["qualifications"] if q["role"] == "reviewer"
        )
        reviewer["max_risk"] = "low"

    def unbind(bindings: dict[str, Any]) -> None:
        bindings["accounts"] = [a for a in bindings["accounts"] if a["name"] != "alice-codex"]

    gateway.rewrite(REGISTRY_FILE, withdraw)
    gateway.rewrite(BINDINGS_FILE, unbind)
    assert store.reload().applied
    now = configuration.refresh(run)
    assert now is not None
    second = decide(candidate, now.gate_inputs(**records))
    assert (second.decision, second.policy_version) == ("blocked", "3/1")
    assert (second.registry_in_force, second.unbound) == ("2026.12.2", ("gpt-codex",))
    assert sorted({blocker.code for blocker in second.blockers}) == [
        "missing_independent_review",
        "policy_denied",
    ]

    # The trusted policy is tightened as well: the run goes on under what is left.
    gateway.rewrite(
        TRUSTED_POLICY_FILE, lambda policy: policy.update(version="4", max_sensitivity="public")
    )
    assert store.reload().applied
    latest = configuration.refresh(run)
    assert latest is not None and latest.policy.version == "3/1/4"
    third = decide(candidate, latest.gate_inputs(**records))
    assert (third.decision, third.policy_version, third.registry_in_force) == (
        "blocked",
        "3/1/4",
        "2026.12.2",
    )

    # Each decision again, from what it names, from the run as it is at any time.
    for decision in (first, second, third):
        for at in (run, now, latest):
            then = configuration.decided_on(at, decision, **records)
            assert then is not None
            assert decide(candidate, then) == decision

    # A decision of other pins is not this run's, and a process that never
    # loaded a version a decision names cannot put its inputs together.
    foreign = second.model_copy(update={"policy_version": "4/1"})
    assert configuration.decided_on(latest, foreign, **records) is None
    gateway.rewrite(REGISTRY_FILE, _raise_registry("2026.12.3"))
    fresh = Configuration(gateway.store())
    assert fresh.decided_on(latest, first, **records) is not None
    assert fresh.decided_on(latest, second, **records) is None


def test_a_refusal_for_inputs_of_another_run_is_never_made_again_as_an_acceptance(
    gateway: Installation,
) -> None:
    """A gate that was given another run's policy refuses to decide, and stays refused.

    The refusal carries the run's own name, which resolves to the run's own
    policy. Under that policy the candidate is accepted, so the run's inputs
    are not what the refusal was made on, and nobody is handed them for it.
    """
    told = _told(gateway)
    configuration, run, candidate, records = (
        told.configuration,
        told.run,
        told.candidate,
        told.records,
    )
    inputs = run.gate_inputs(**records)
    assert decide(candidate, inputs).decision == "accepted"

    # Trusted version 4, restricted by version 5: a policy, and not this run's.
    trusted = gateway.documents[TRUSTED_POLICY_FILE]
    theirs = effective_policy(
        TrustedPolicy.parse({**trusted, "version": "4"}),
        run.definition.policy,
        run.definition.config,
    )
    left = restricted(
        theirs, TrustedPolicy.parse({**trusted, "version": "5", "human_approval_from": "medium"})
    )
    assert left is not None and left.version == "4/1/5"
    refusal = decide(candidate, replace(inputs, policy=left, accepted=theirs))
    assert (refusal.decision, refusal.policy_version, refusal.foreign_inputs) == (
        "blocked",
        "3/1",
        ("trusted_policy",),
    )
    assert [(blocker.code, blocker.message) for blocker in refusal.blockers] == [
        ("stale_evidence", "the trusted policy at hand is not the version the run was pinned to")
    ]
    assert (refusal.evidence, refusal.required_checks) == ((), ())
    assert configuration.policy_named(run, refusal.policy_version) == run.accepted

    # There are no inputs of the run to make it on again, now or once the
    # operator's documents have moved to those versions themselves.
    assert configuration.decided_on(run, refusal, **records) is None
    for version, change in (("4", {}), ("5", {"human_approval_from": "medium"})):
        gateway.rewrite(
            TRUSTED_POLICY_FILE, lambda policy, v=version, c=change: policy.update(version=v, **c)
        )
        assert told.store.reload().applied
        now = configuration.refresh(run)
        assert now is not None
        assert configuration.decided_on(now, refusal, **records) is None
    # The same holds for a registry or a project configuration that was not the run's.
    other = ModelRegistry.parse({**gateway.documents[REGISTRY_FILE], "version": "2026.12.9"})
    stale = decide(candidate, replace(inputs, registry=other))
    assert (stale.decision, stale.foreign_inputs) == ("blocked", ("registry",))
    assert configuration.decided_on(run, stale, **records) is None

    # The same refusal without the names of its inputs, as a writer that did
    # not know the field left it, is not read as an ordinary one: the run's
    # own inputs would be handed out for it and give an acceptance.
    unmarked = stale.model_dump(mode="json")
    for document in ({**unmarked, "foreign_inputs": []}, _without(unmarked, "foreign_inputs")):
        with pytest.raises(ValidationError, match="comes with the input's name"):
            type(stale).parse(document)


def _without(document: dict[str, Any], key: str) -> dict[str, Any]:
    return {name: value for name, value in document.items() if name != key}


def test_a_reload_a_run_never_met_is_no_part_of_its_history(gateway: Installation) -> None:
    """A run meets the operator's policy where it is refreshed, and nowhere else.

    The operator tightens the policy, withdraws execution while the run does
    nothing, and gives everything back. The run was refreshed under the first
    and under the last of those. Its records tell of two later policies, as
    ``journeys/execute-accepted-restored.yaml`` does, and a journey that named
    the one in between would tell of a run that went on where it could not.
    """
    store = gateway.store()
    configuration = Configuration(store)
    run = configuration.pin(gateway.principal, gateway.request())
    assert (run.mode, run.policy.version) == (Mode.EXECUTE, "3/1")
    approval = gateway.documents[TRUSTED_POLICY_FILE]["human_approval_from"]

    def reload(version: str, **changes: Any) -> None:
        gateway.rewrite(
            TRUSTED_POLICY_FILE, lambda policy: policy.update(version=version, **changes)
        )
        assert store.reload().applied

    reload("4", human_approval_from="medium")
    met = configuration.refresh(run)
    assert met is not None and met.policy.version == "3/1/4"
    # Nothing is dispatched while execution is withdrawn. Had the run been
    # asked then, it would have ended there.
    reload("5", allowed_modes=["plan"])
    assert configuration.refresh(run) is None
    reload("6", allowed_modes=["plan", "execute"], human_approval_from=approval)
    again = configuration.refresh(run)
    assert again is not None and again.policy == run.policy
    assert [stage.policy.version for stage in (run, met, again)] == ["3/1", "3/1/4", "3/1"]


def test_a_decision_is_made_again_only_for_its_own_run_and_pin(gateway: Installation) -> None:
    """The inputs of a run are put together from its pin, for its identity, for its decision."""
    told = _told(gateway)
    configuration, run, records = told.configuration, told.run, told.records
    decision = decide(told.candidate, run.gate_inputs(**records))
    assert configuration.decided_on(run, decision, **records) is not None

    another = decision.model_copy(update={"run_id": "run_" + "f" * 32})
    with pytest.raises(ValueError, match="the decision is not of this run"):
        configuration.decided_on(run, another, **records)

    # An identity that was not recorded from this pin: another commit, another
    # checkout, another caller, another mode, other versions. The static
    # journey's identity is all of that at once.
    identity = records["identity"]
    workspace, versions = identity.workspace, identity.config_versions
    journey = harness.load_journey(ROOT, dict(harness.journeys(ROOT))["execute-accepted"])
    strangers = {
        "commit": {"workspace": workspace.model_copy(update={"base_revision": "1" * 40})},
        "checkout": {"workspace": workspace.model_copy(update={"root": "/srv/work/infra-live"})},
        "caller": {"principal": Principal(id="bob", tenant="acme", auth="local_process")},
        "mode": {"mode": Mode.PLAN},
        "versions": {"config_versions": versions.model_copy(update={"registry": "2026.12.9"})},
        "journey": journey.identity.model_dump(),
    }
    for change in strangers.values():
        stranger = identity.model_copy(update=change)
        given = {**records, "identity": stranger}
        with pytest.raises(ValueError, match="the identity is not of the run this pin was made"):
            run.gate_inputs(**given)
        with pytest.raises(ValueError, match="the identity is not of the run this pin"):
            configuration.decided_on(run, decision, **given)


def test_the_machines_logins_are_read_once_for_an_eligibility_decision(
    gateway: Installation, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = gateway.configuration().pin(gateway.principal, gateway.request())
    before = run.eligibility(Sensitivity.INTERNAL, INTERACTIVE)
    asked: list[str] = []
    bound_on = ModelEntry.bound_on

    def counting(entry: ModelEntry, bindings: Any) -> bool:
        asked.append(entry.id)
        return bound_on(entry, bindings)

    monkeypatch.setattr(ModelEntry, "bound_on", counting)
    assert run.eligibility(Sensitivity.INTERNAL, INTERACTIVE) == before
    assert sorted(asked) == sorted(entry.id for entry in run.snapshot.registry.models)


def test_a_fallback_edge_belongs_to_the_model_it_was_given_to(gateway: Installation) -> None:
    """An ID that names another model today has none of the edges the run pinned for it."""
    store = gateway.store()
    configuration = Configuration(store)
    run = configuration.pin(gateway.principal, gateway.request())
    asked = {"sensitivity": Sensitivity.INTERNAL, "use_mode": INTERACTIVE}
    step = {"risk": RiskLevel.HIGH, "replaces": "claude-sonnet", **asked}
    assert run.dispatch_refusal("gpt-codex", Role.IMPLEMENTER, **step) is None

    def repoint(registry: dict[str, Any]) -> None:
        registry["version"] = "2026.12.2"
        # The same ID and the same edge, and another model behind the ID.
        registry["models"][0]["model"] = "claude-sonnet-next"

    gateway.rewrite(REGISTRY_FILE, repoint)
    assert store.reload().applied
    now = configuration.refresh(run)
    assert now is not None
    assert now.today is not None
    assert "gpt-codex" in now.today.registry.models[0].fallback
    assert not now.may_replace("claude-sonnet", "gpt-codex")
    assert now.dispatch_refusal("gpt-codex", Role.IMPLEMENTER, **step) == "fallback"


def test_a_step_that_starts_billing_since_needs_the_persons_word(gateway: Installation) -> None:
    inherit = {**_fixture("ProjectPolicy", "infra-inherit.yaml"), "version": "2"}
    _commit(gateway.repository, {POLICY_FILE: inherit})

    def metered_twice(registry: dict[str, Any]) -> None:
        cheap = copy.deepcopy(registry["models"][3])
        cheap.update(id="kimi-small", model="kimi-small-1", fallback=[])
        registry["models"][3]["fallback"] = ["kimi-small"]
        registry["models"].append(cheap)

    gateway.rewrite(REGISTRY_FILE, metered_twice)
    store = gateway.store()
    configuration = Configuration(store)
    run = configuration.pin(gateway.principal, gateway.request())
    step = {
        "risk": RiskLevel.LOW,
        "replaces": "kimi-coder",
        "sensitivity": Sensitivity.PUBLIC,
        "use_mode": INTERACTIVE,
    }
    # From one metered model to another: the person has agreed to be billed.
    assert run.dispatch_refusal("kimi-small", Role.IMPLEMENTER, **step) is None

    def unpriced(registry: dict[str, Any]) -> None:
        registry["version"] = "2026.12.2"
        registry["models"][3]["cost"] = {"kind": "unknown"}

    gateway.rewrite(REGISTRY_FILE, unpriced)
    assert store.reload().applied
    now = configuration.refresh(run)
    assert now is not None
    assert now.dispatch_refusal("kimi-small", Role.IMPLEMENTER, **step) == "paid_fallback_consent"
    assert now.dispatch_refusal("kimi-small", Role.IMPLEMENTER, consent=True, **step) is None


def test_a_run_that_waited_is_asked_again_before_its_first_dispatch(gateway: Installation) -> None:
    """Accepted is not dispatched. What was withdrawn while a run waited is not used by it."""
    inherit = {**_fixture("ProjectPolicy", "infra-inherit.yaml"), "version": "2"}
    _commit(gateway.repository, {POLICY_FILE: inherit})
    store = gateway.store()
    configuration = Configuration(store)
    queued = configuration.pin(gateway.principal, gateway.request())

    def withdraw(registry: dict[str, Any]) -> None:
        registry["version"] = "2026.12.2"
        registry["models"][3]["use_modes"][0] = {
            "mode": "personal_interactive",
            "status": "prohibited",
        }

    gateway.rewrite(REGISTRY_FILE, withdraw)
    assert store.reload().applied
    asked = (Role.IMPLEMENTER,)
    told = {"sensitivity": Sensitivity.PUBLIC, "use_mode": INTERACTIVE, "risk": RiskLevel.LOW}
    # The pin answers for the moment the run was accepted, which is why it is not asked.
    assert queued.dispatch_refusal("kimi-coder", *asked, **told) is None
    first = configuration.refresh(queued)
    assert first is not None
    assert first.dispatch_refusal("kimi-coder", *asked, **told) == "use_mode"


def test_a_refresh_is_one_reading_of_today(gateway: Installation) -> None:
    """The bindings and the restrictions of a refreshed run are of one moment."""
    store = gateway.store()
    configuration = Configuration(store)
    run = configuration.pin(gateway.principal, gateway.request())
    gateway.rewrite(REGISTRY_FILE, _raise_registry("2026.12.2"))
    assert store.reload().applied
    readings: list[Any] = []
    snapshots = iter([store.current, store.pinned(run.versions)])

    class Moving(type(store)):  # type: ignore[misc]
        @property
        def current(self) -> Any:
            readings.append(next(snapshots))
            return readings[-1]

    store.__class__ = Moving
    now = configuration.refresh(run)
    assert now is not None and len(readings) == 1
    assert now.today is readings[0] and now.snapshot.bindings is readings[0].bindings


def test_a_run_does_not_outlive_its_callers_place_on_the_machine(gateway: Installation) -> None:
    """A login is one person's: bindings that now serve somebody else do not continue the run."""
    store = gateway.store()
    configuration = Configuration(store)
    run = configuration.pin(gateway.principal, gateway.request())
    assert configuration.refresh(run) is not None

    gateway.rewrite(
        TRUSTED_POLICY_FILE, lambda policy: policy.update(version="4", allowed_modes=["plan"])
    )
    assert store.reload().applied
    assert configuration.refresh(run) is None

    gateway.rewrite(
        TRUSTED_POLICY_FILE,
        lambda policy: policy.update(version="5", allowed_modes=["plan", "execute"]),
    )
    assert store.reload().applied
    assert configuration.refresh(run) is not None
    gateway.rewrite(
        BINDINGS_FILE, lambda bindings: bindings["identities"][0].update(principal="bob")
    )
    assert store.reload().applied
    assert configuration.refresh(run) is None


def test_a_project_narrows_what_each_role_may_be_given(gateway: Installation) -> None:
    """Role profiles are portable: the operator's ceiling, narrowed by the repository."""
    run = gateway.configuration().pin(gateway.principal, gateway.request())
    assert {entry.profile: entry.capabilities for entry in run.policy.profiles} == {
        "planner": ("read-repo", "monitoring-read"),
        "reviewer": ("read-repo",),
        "worker": ("read-repo", "edit-files", "terraform"),
    }
    # Another project on the same machine leaves its reviewer the operator's ceiling,
    # and one that gives up a capability gives it up for every role.
    less = _policy(allowed_capabilities=["read-repo", "monitoring-read"], profiles=[])
    _commit(gateway.repository, {POLICY_FILE: less})
    policy = gateway.configuration().pin(gateway.principal, gateway.request()).policy
    assert policy.capabilities_of("reviewer") == ("read-repo", "monitoring-read")
    assert policy.capabilities_of("worker") == ("read-repo",)


# --- one portable project, two machines -----------------------------------------------------------


def test_one_project_definition_runs_under_two_local_bindings(tmp_path: Path) -> None:
    gateway = _install(tmp_path / "gateway", "gateway.yaml", "alice")
    clone = tmp_path / "laptop" / "src" / "infra-live"
    clone.parent.mkdir(parents=True)
    subprocess.run(
        ["git", "clone", "-q", str(gateway.repository), str(clone)], check=True, capture_output=True
    )
    laptop = _install(tmp_path / "laptop", "laptop-direct-mcp.yaml", "bob", clone)

    runs = [
        installation.configuration().pin(installation.principal, installation.request())
        for installation in (gateway, laptop)
    ]
    assert runs[0].policy == runs[1].policy
    assert runs[0].versions == runs[1].versions
    assert runs[0].definition == runs[1].definition
    assert runs[0].workspace.base_revision == runs[1].workspace.base_revision
    assert runs[0].workspace.root != runs[1].workspace.root
    # The same data, the same policy, and each machine's own logins.
    eligible = [run.eligibility(Sensitivity.INTERNAL, INTERACTIVE).eligible_models for run in runs]
    assert eligible == [("claude-sonnet", "claude-haiku", "gpt-codex"), ()]


def test_a_ledger_records_what_one_pin_read(gateway: Installation) -> None:
    """The commit and the versions of a run were read together, whatever is committed next."""
    configuration = gateway.configuration()
    request = gateway.request()
    run = configuration.pin(gateway.principal, request)
    newer = {**_fixture("ProjectConfig", "infra.yaml"), "version": "2"}
    _commit(gateway.repository, {PROJECT_FILE: newer, POLICY_FILE: _policy()})

    store = ReferenceStore(run.authority(), run.versions, toplevel, timedelta(days=7))
    accepted = store.open().submit(Caller(gateway.principal), request, NOW)
    assert accepted.created
    identity = store._state.runs[accepted.run_id].identity
    assert identity.workspace == run.workspace
    assert identity.workspace.base_revision != _git(gateway.repository, "rev-parse", "HEAD")
    assert (identity.config_versions.project_config, identity.config_versions.project_policy) == (
        "1",
        "1",
    )
    # The pin is one caller's, for one workspace, in the mode that was authorized.
    ((key, (grant,)),) = run.authority().items()
    assert key == ("acme", "alice")
    assert (grant.project, sorted(grant.modes)) == ("infra", [Mode.EXECUTE])


def test_a_pin_for_a_plan_admits_no_execution(gateway: Installation) -> None:
    """The project allows both modes. What was authorized is the one that was asked for."""
    configuration = gateway.configuration()
    plan = configuration.pin(gateway.principal, gateway.request("plan-jira.json"))
    assert Mode.EXECUTE in plan.policy.allowed_modes
    ((grant,),) = plan.authority().values()
    assert grant.modes == {Mode.PLAN}
    ledger = ReferenceStore(plan.authority(), plan.versions, toplevel, timedelta(days=7)).open()
    with pytest.raises(LedgerError) as refused:
        ledger.submit(Caller(gateway.principal), gateway.request(), NOW)
    assert refused.value.code is ErrorCode.MODE_NOT_ALLOWED
    assert ledger.submit(Caller(gateway.principal), gateway.request("plan-jira.json"), NOW).created


# --- credentials ------------------------------------------------------------------------------


def test_a_reference_is_resolved_when_it_is_used(tmp_path: Path) -> None:
    secret = resolve_credential("env:ROUTER_TEST_KEY", environ={"ROUTER_TEST_KEY": "s3cr3t"})
    assert secret.reveal() == "s3cr3t"
    assert "s3cr3t" not in f"{secret!r} {secret}"

    token = tmp_path / "token"
    token.write_text("from-a-file\n", encoding="utf-8")
    token.chmod(0o600)
    assert resolve_credential(f"file:{token}").reveal() == "from-a-file"
    token.chmod(0o640)
    with pytest.raises(CredentialError, match="accessible to group or others"):
        resolve_credential(f"file:{token}")

    assert resolve_credential("vault:kv/x#k", providers={"vault": lambda _: "v"}).reveal() == "v"


def test_a_credential_file_is_judged_as_it_was_opened(tmp_path: Path) -> None:
    secret = tmp_path / "token"
    secret.write_text("s3cr3t\n")
    secret.chmod(0o600)
    # A mounted secret is reached through a link. The file it ends at is what counts.
    link = tmp_path / "current"
    link.symlink_to(secret)
    assert resolve_credential(f"file:{link}").reveal() == "s3cr3t"
    secret.chmod(0o640)
    with pytest.raises(CredentialError, match="accessible to group or others"):
        resolve_credential(f"file:{link}")
    # Something else in the file's place is a refusal like any other.
    with pytest.raises(CredentialError, match="not a regular file"):
        resolve_credential(f"file:{tmp_path}")
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe, 0o600)
    with pytest.raises(CredentialError, match="not a regular file"):
        resolve_credential(f"file:{pipe}")


@pytest.mark.parametrize(
    ("reference", "message"),
    [
        ("native:alice-claude", "the router never reads it"),
        ("env:ROUTER_TEST_UNSET", "resolves to nothing"),
        ("vault:kv/agent-router/moonshot#api_key", "no store for 'vault' references"),
        ("file:/nonexistent/token", "missing or unreadable"),
    ],
)
def test_a_reference_that_cannot_be_resolved_says_so_without_a_value(
    reference: str, message: str
) -> None:
    with pytest.raises(CredentialError, match=message):
        resolve_credential(reference, environ={})


# --- a vault reference, read by the operator's program (ADR 0027) ------------------------------

#: Made here at run time: nothing in the repository reads like a credential.
_ACCOUNT = credentials._account
VAULT_VALUE = "-".join(("value", "of", "a", "stand-in", "vault", "0123456789"))
VAULT_REFERENCE = "vault:kv/data/team/openviking#api_key"


def vault_program(directory: Path, body: str | None = None, *, mode: int = 0o700) -> Path:
    """A stand-in for the operator's vault program, in a directory of its own.

    It notes what it was started with beside itself (``vault_seen``), then does
    ``body``, or prints ``VAULT_VALUE`` with a line end.
    """
    directory.mkdir(parents=True, exist_ok=True)
    program = directory / "vault-field"
    notes = directory / "vault-field.seen"
    program.write_text(
        f"#!{sys.executable} -I\n"
        "import json, os, subprocess, sys, time\n"
        f"with open({str(notes)!r}, 'a') as notes:\n"
        "    notes.write(json.dumps({'arguments': sys.argv[1:], 'environment': dict(os.environ),"
        " 'directory': os.getcwd(), 'input': sys.stdin.read()}) + '\\n')\n"
        + (body if body is not None else f"print({VAULT_VALUE!r})\n"),
        encoding="utf-8",
    )
    program.chmod(mode)
    return program


def vault_seen(program: Path) -> list[dict[str, Any]]:
    """Every start of a stand-in vault program, in order."""
    notes = program.with_name(program.name + ".seen")
    if not notes.exists():
        return []
    return [json.loads(line) for line in notes.read_text(encoding="utf-8").splitlines()]


def _bindings(program: Path | str, **more: Any) -> LocalBindings:
    document = _fixture("LocalBindings", "gateway.yaml")
    document["vault"] = {"program": str(program), **more.pop("vault", {})}
    document.update(more)
    return LocalBindings.parse(document)


def test_a_vault_reference_is_read_by_the_operator_s_program_at_each_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    value = tmp_path / "value"
    value.write_text("first-value-0001\n", encoding="utf-8")
    program = vault_program(tmp_path / "bin", f"print(open({str(value)!r}).read().strip())\n")
    bindings = _bindings(program)
    # Whoever started the router has a Vault login of its own: it is not the program's.
    monkeypatch.setenv("VAULT_TOKEN", "the-front-end-s-own")
    monkeypatch.setenv("AGENT_ROUTER_RUN", "something of a run's")

    secret = resolve_credential(VAULT_REFERENCE, bindings=bindings)
    assert secret.reveal() == "first-value-0001"
    # Rotated in the store: the next use reads the new value, nothing is cached.
    value.write_text("second-value-0002\n", encoding="utf-8")
    assert resolve_credential(VAULT_REFERENCE, bindings=bindings).reveal() == "second-value-0002"

    [first, second] = vault_seen(program)
    # The path and the field as two arguments, nothing on its input, from the root.
    assert first["arguments"] == ["kv/data/team/openviking", "api_key"]
    assert first["input"] == "" and first["directory"] == "/"
    # Its environment is the router's few words, and nothing of whoever started the router.
    environment = first["environment"]
    assert set(environment) <= {"PATH", "HOME", "LANG", "USER", "LOGNAME"}
    assert environment["PATH"] == basics.PATH and environment["LANG"] == "C.UTF-8"
    assert environment["HOME"] == basics.home_of(os.environ)
    assert second["environment"] == environment


@pytest.mark.parametrize(
    ("rest", "message"),
    [
        ("kv/data/team/openviking", "names its field"),
        ("-kv/data#api_key", "each name of it beginning"),
        ("kv/data/team#-api_key", "each name of it beginning"),
        ("kv//team#api_key", "each name of it beginning"),
        ("/kv/team#api_key", "each name of it beginning"),
        ("kv/team/#api_key", "each name of it beginning"),
        ("kv/team#api_key#more", "each name of it beginning"),
        ("kv/team#", "each name of it beginning"),
        ("kv/.hidden#api_key", "each name of it beginning"),
        ("kv/team#api/key", "each name of it beginning"),
    ],
)
def test_a_vault_reference_names_a_path_and_a_field_no_option_is_read_from(
    tmp_path: Path, rest: str, message: str
) -> None:
    program = vault_program(tmp_path / "bin")
    with pytest.raises(CredentialError, match=message):
        resolve_credential(f"vault:{rest}", bindings=_bindings(program))
    assert vault_seen(program) == []


#: A vault program that prints the value and then fails, or fails in another way.
FAILING = {
    "exits": (
        f"print({VAULT_VALUE!r}); sys.stderr.write({VAULT_VALUE!r}); sys.exit(3)",
        "status 3",
    ),
    "signal": (f"print({VAULT_VALUE!r}, flush=True); os.kill(os.getpid(), 9)", "signal 9"),
    "nothing": ("", "printed nothing"),
    "a line end": ("print()", "printed nothing"),
    "too much": ("sys.stdout.write('x' * 20000)", "more than 16384 bytes"),
    "not text": ("sys.stdout.buffer.write(b'\\xff\\xfe' + b'abc')", "not UTF-8 text"),
    "two lines": (f"print({VAULT_VALUE!r}); print('more')", "more than one line"),
    "a control": (f"sys.stdout.write({VAULT_VALUE!r} + '\\r\\n')", "a control character"),
    # Neither a control character nor a line end of the C library, and a line break all the same.
    "a line separator": (f"print({VAULT_VALUE!r} + '\\u2028more')", "more than one line"),
    "a paragraph separator": (f"print({VAULT_VALUE!r} + '\\u2029more')", "more than one line"),
}


@pytest.mark.parametrize("way", sorted(FAILING))
def test_a_vault_program_that_fails_is_refused_with_its_reason_and_without_its_output(
    tmp_path: Path, way: str, capfd: pytest.CaptureFixture[str]
) -> None:
    body, message = FAILING[way]
    program = vault_program(tmp_path / "bin", body + "\n")
    with pytest.raises(CredentialError, match=message) as refused:
        resolve_credential(VAULT_REFERENCE, bindings=_bindings(program))
    # Never what it printed, and never the reference: the error may reach a model.
    assert VAULT_VALUE not in str(refused.value) and "kv/data" not in str(refused.value)
    assert len(vault_seen(program)) == 1
    # Its standard error went nowhere: not to the router's.
    assert VAULT_VALUE not in "".join(capfd.readouterr())


def _alive(pid: int) -> bool:
    """Whether a process is there and not only a zombie waiting to be reaped."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return state != "Z"


@pytest.mark.parametrize("closes", [False, True])
def test_a_vault_program_that_does_not_finish_is_ended_with_what_it_started(
    tmp_path: Path, closes: bool
) -> None:
    started = tmp_path / "bin" / "started"
    # One that keeps printing nothing, and one that closed its output and stays.
    body = (
        # Not on the program's output: what holds it open is the program alone.
        "child = subprocess.Popen(['/bin/sleep', '60'], stdout=subprocess.DEVNULL)\n"
        f"open({str(started)!r}, 'w').write(str(child.pid))\n"
        + ("os.close(1)\n" if closes else "")
        + "time.sleep(60)\n"
    )
    program = vault_program(tmp_path / "bin", body)
    began = time.monotonic()
    with pytest.raises(CredentialError, match="did not finish within 1 s"):
        resolve_credential(
            VAULT_REFERENCE, bindings=_bindings(program, vault={"timeout_seconds": 1})
        )
    assert time.monotonic() - began < 10
    pid = int(started.read_text())
    deadline = time.monotonic() + 5
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(pid)


#: An account that is not the test's, for a test run as root (``test_accounts``).
_STAND_IN = 4242


def test_a_vault_program_that_is_not_the_operator_s_alone_is_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(program: Path | str, message: str, **more: Any) -> None:
        with pytest.raises(CredentialError, match=message) as error:
            resolve_credential(VAULT_REFERENCE, bindings=_bindings(program, **more))
        assert "kv/data" not in str(error.value)

    refused(tmp_path / "nowhere" / "vault-field", "not used: it is not there")
    refused(tmp_path / "vault-field-missing", "not used: it is not there")
    program = vault_program(tmp_path / "bin")
    # As root, the test's files are root's, which keep root's rule (TCD-96).
    root = os.geteuid() == 0
    # Writable by somebody else: the file, or a directory on the way to it.
    program.chmod(0o702)
    refused(program, "it is writable by others")
    program.chmod(0o770)
    refused(
        program, "it is root's and writable by its group" if root else "it is writable by its group"
    )
    program.chmod(0o700)
    (tmp_path / "bin").chmod(0o707)
    refused(program, "a directory on the way is writable by others")
    (tmp_path / "bin").chmod(0o770)
    refused(
        program,
        "a directory of root's on the way is writable by its group"
        if root
        else "a directory on the way is writable by its group",
    )
    (tmp_path / "bin").chmod(0o700)
    # A link, as the program or on the way to it: the bindings name the file itself.
    (tmp_path / "link").symlink_to(program)
    refused(tmp_path / "link", "it is a link")
    (tmp_path / "way").symlink_to(tmp_path / "bin")
    refused(tmp_path / "way" / "vault-field", "a name on the way to it is a link")
    refused(tmp_path / "bin", "it is not a regular file")
    refused(program / "more", "a name on the way to it is not a directory")
    # Not executable: walked, and not started.
    program.chmod(0o600)
    refused(program, "could not be started")
    program.chmod(0o700)
    assert vault_seen(program) == []
    # Somebody else's: a directory on the way, or the program in a directory nobody
    # else may change a name of (``/tmp``, sticky).
    if root:
        # Root's is anybody's own here: somebody else's is what is given to another account.
        os.chown(tmp_path / "bin", _STAND_IN, _STAND_IN)
        refused(program, "a directory on the way is another user's")
        os.chown(tmp_path / "bin", 0, 0)
        with tempfile.NamedTemporaryFile(dir="/tmp", prefix="vault-field-") as lying:
            Path(lying.name).chmod(0o700)
            os.chown(lying.name, _STAND_IN, _STAND_IN)
            refused(lying.name, "not used: it is another user's")
    else:
        others = os.geteuid() + 1
        monkeypatch.setattr(os, "geteuid", lambda: others)
        refused(program, "a directory on the way is another user's")
        with tempfile.NamedTemporaryFile(dir="/tmp", prefix="vault-field-") as lying:
            Path(lying.name).chmod(0o700)
            refused(lying.name, "not used: it is another user's")
        monkeypatch.undo()
    assert resolve_credential(VAULT_REFERENCE, bindings=_bindings(program)).reveal() == VAULT_VALUE


def test_a_group_of_the_router_s_user_s_alone_is_that_user_on_the_way_to_the_program(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = vault_program(tmp_path / "bin", mode=0o770)
    (tmp_path / "bin").chmod(0o770)
    if os.geteuid() == 0:
        # Root's own keep root's rule, and root's group is never one of the user's alone
        # (``test_a_program_of_root_s_that_its_group_may_write_is_not_run``): the way is
        # walked as a stand-in user it is given to, with a group of the stand-in's (TCD-96).
        for path in (tmp_path / "bin", program):
            os.chown(path, _STAND_IN, _STAND_IN)
        monkeypatch.setattr(git_reader.os, "geteuid", lambda: _STAND_IN)
    # A group with nobody else in it, on a file system where the mode alone decides.
    monkeypatch.setattr(git_reader, "_mount", lambda handle: ("ext4", frozenset({"rw"})))
    monkeypatch.setattr(git_reader, "_mode_decides", lambda handle: None)
    monkeypatch.setattr(git_reader.Accounts, "others_in", lambda self, gid: None)
    # Without the operator's word it is a group all the same.
    with pytest.raises(CredentialError, match="writable by its group$"):
        resolve_credential(VAULT_REFERENCE, bindings=_bindings(program))
    # With it (ADR 0024), the group is the user.
    bound = _bindings(program, private_groups=True)
    assert resolve_credential(VAULT_REFERENCE, bindings=bound).reveal() == VAULT_VALUE
    # With somebody else in it, it is not; nor where more than the mode decides.
    monkeypatch.setattr(git_reader.Accounts, "others_in", lambda self, gid: "bob is in it")
    with pytest.raises(CredentialError, match="on the way is writable by its group, and bob"):
        resolve_credential(VAULT_REFERENCE, bindings=bound)
    (tmp_path / "bin").chmod(0o700)
    with pytest.raises(CredentialError, match="it is writable by its group, and bob is in it"):
        resolve_credential(VAULT_REFERENCE, bindings=bound)
    monkeypatch.setattr(git_reader.Accounts, "others_in", lambda self, gid: None)
    monkeypatch.setattr(git_reader, "_mode_decides", lambda handle: "it has an access list")
    with pytest.raises(CredentialError, match="its group, and it has an access list"):
        resolve_credential(VAULT_REFERENCE, bindings=bound)


def test_a_program_of_root_s_that_its_group_may_write_is_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Root's group is nobody's alone: a program of root's that it may write is refused, the
    operator's word on groups or not."""
    program = vault_program(tmp_path / "bin", mode=0o770)
    real = os.fstat
    mine = program.stat()

    def as_root(handle: int) -> os.stat_result:
        found = real(handle)
        if (found.st_dev, found.st_ino) != (mine.st_dev, mine.st_ino):
            return found
        fields = list(found)
        fields[4] = 0
        return os.stat_result(fields)

    monkeypatch.setattr(git_reader.os, "fstat", as_root)
    monkeypatch.setattr(git_reader.Accounts, "others_in", lambda self, gid: None)
    with pytest.raises(CredentialError, match="it is root's and writable by its group"):
        resolve_credential(VAULT_REFERENCE, bindings=_bindings(program, private_groups=True))


def test_a_program_is_walked_only_by_a_canonical_whole_path() -> None:
    for name in ("vault-field", "bin/vault-field", "/usr/bin/../bin/true", "/usr//bin/true", "/"):
        assert git_reader.walk_program(name) == "it is not named by a canonical whole path"
    assert git_reader.walk_program("/usr/bin/env") is None


def test_a_vault_reference_without_a_program_bound_is_not_read() -> None:
    bindings = LocalBindings.parse(_fixture("LocalBindings", "gateway.yaml"))
    with pytest.raises(CredentialError, match="no vault program is bound"):
        resolve_credential(VAULT_REFERENCE, bindings=bindings)
    with pytest.raises(CredentialError, match="no vault program is bound"):
        resolve_credential(VAULT_REFERENCE)
    # ``keyring:`` stays without a store (ADR 0027).
    with pytest.raises(CredentialError, match="no store for 'keyring' references"):
        resolve_credential("keyring:team/openviking", bindings=bindings)


def test_what_a_vault_program_leaves_behind_is_ended_with_it_also_when_it_succeeds(
    tmp_path: Path,
) -> None:
    """A helper in a session of its own is out of the program's process group: it is ended all
    the same, because the program runs under a child subreaper (``runtime.process``)."""
    left = tmp_path / "left.pid"
    body = (
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
        " start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)\n"
        f"open({str(left)!r}, 'w').write(str(child.pid))\n"
        f"print({VAULT_VALUE!r})\n"
    )
    program = vault_program(tmp_path / "bin", body)
    assert resolve_credential(VAULT_REFERENCE, bindings=_bindings(program)).reveal() == VAULT_VALUE
    assert not _alive(int(left.read_text()))


def _ended(**how: Any) -> Callable[..., process.Ended]:
    """A stand-in for ``process.run`` that prints the value and ends as it is told."""

    def run(*args: Any, raw: Callable[[bytes], None], **named: Any) -> process.Ended:
        raw(VAULT_VALUE.encode() + b"\n")
        ended: dict[str, Any] = dict(
            how="exited",
            exit=0,
            signal=None,
            unstarted=None,
            unstarted_errno=None,
            left=0,
            refused=None,
            unread=None,
            error_output="",
            seconds=0.1,
        )
        return process.Ended(**{**ended, **how})

    return run


@pytest.mark.parametrize(
    ("how", "message"),
    [
        ({"left": 1}, "what the vault program started could not all be ended"),
        ({"left": None}, "how the vault program and what it started ended is not known"),
        ({"refused": "prctl: not set"}, r"was not started \(prctl: not set\)"),
        ({"unstarted": "Exec format error"}, r"could not be started \(Exec format error\)"),
        ({"how": "interrupted"}, "was ended before it finished"),
        ({"how": "unread"}, "was ended before it finished"),
        ({"exit": None}, "how the vault program ended is not known"),
    ],
)
def test_a_vault_program_whose_end_is_not_all_known_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: dict[str, Any], message: str
) -> None:
    """Status 0 is not enough: the value is used only when the program and everything it
    started are known to have ended, by themselves."""
    program = vault_program(tmp_path / "bin")
    monkeypatch.setattr(credentials.process, "run", _ended(**how))
    with pytest.raises(CredentialError, match=message) as refused:
        resolve_credential(VAULT_REFERENCE, bindings=_bindings(program))
    assert VAULT_VALUE not in str(refused.value)
    monkeypatch.setattr(credentials.process, "run", _ended())
    assert resolve_credential(VAULT_REFERENCE, bindings=_bindings(program)).reveal() == VAULT_VALUE


@pytest.mark.parametrize("status", [0, 4])
def test_a_vault_program_s_status_is_known_where_the_router_ignores_its_children(
    tmp_path: Path, status: int
) -> None:
    """With ``SIGCHLD`` ignored the kernel reaps a child by itself and its status is lost:
    ``subprocess`` reads it as 0. The supervisor that runs the program sets it back, so a
    program that failed is not taken for one that printed its value."""
    program = vault_program(tmp_path / "bin", f"print({VAULT_VALUE!r}); sys.exit({status})\n")
    bindings = json.dumps(_bindings(program).model_dump(mode="json"))
    script = (
        "import json, signal, sys\n"
        "signal.signal(signal.SIGCHLD, signal.SIG_IGN)\n"
        "from agent_router.config import credentials\n"
        "from agent_router.contracts.project import LocalBindings\n"
        f"credentials._account = lambda: ('router-user', {str(tmp_path)!r})\n"
        f"bindings = LocalBindings.parse(json.loads({bindings!r}))\n"
        "try:\n"
        f"    credentials.resolve({VAULT_REFERENCE!r}, bindings=bindings)\n"
        "except credentials.CredentialError as error:\n"
        "    print(error)\n"
        "else:\n"
        "    print('read')\n"
    )
    ran = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=120, check=False
    )
    assert ran.returncode == 0, ran.stderr
    said = "read" if status == 0 else f"the vault program exited with status {status}"
    assert ran.stdout.strip() == said
    assert VAULT_VALUE not in ran.stdout + ran.stderr


def test_a_vault_program_is_given_the_account_database_s_home_not_the_launcher_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The supervisor has the environment of whichever front end started it: a ``HOME`` of its
    does not send the program to look for its login somewhere else."""
    program = vault_program(tmp_path / "bin")
    monkeypatch.setenv("HOME", str(tmp_path / "the-launcher-s"))
    monkeypatch.setenv("USER", "somebody-else")
    monkeypatch.setattr(credentials, "_account", lambda: ("router-user", "/the/account/home"))
    resolve_credential(VAULT_REFERENCE, bindings=_bindings(program))
    [seen] = vault_seen(program)
    assert seen["environment"]["HOME"] == "/the/account/home"
    assert seen["environment"]["USER"] == seen["environment"]["LOGNAME"] == "router-user"


@pytest.mark.parametrize(
    "account", [None, ("router-user", ""), ("router-user", "home/router-user")]
)
def test_a_vault_program_is_not_run_without_a_home_in_the_account_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, account: tuple[str, str] | None
) -> None:
    program = vault_program(tmp_path / "bin")
    monkeypatch.setattr(credentials, "_account", lambda: account)
    with pytest.raises(CredentialError, match="gives the router's user no home"):
        resolve_credential(VAULT_REFERENCE, bindings=_bindings(program))
    assert vault_seen(program) == []


def test_the_router_s_user_is_read_from_the_account_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listed = pwd.struct_passwd(("router-user", "x", 4321, 4321, "", "/home/router-user", "/bin/sh"))
    asked: list[int] = []

    def found(uid: int) -> pwd.struct_passwd:
        asked.append(uid)
        return listed

    monkeypatch.setattr(credentials.pwd, "getpwuid", found)
    assert _ACCOUNT() == ("router-user", "/home/router-user")
    assert asked == [os.geteuid()]

    def unlisted(uid: int) -> pwd.struct_passwd:
        raise KeyError(uid)

    monkeypatch.setattr(credentials.pwd, "getpwuid", unlisted)
    assert _ACCOUNT() is None


@pytest.mark.parametrize(
    ("value", "written"),
    [
        (VAULT_VALUE, VAULT_VALUE),
        # As JSON writes it.
        ('a-ä-"token"', r"a-ä-\"token\""),
        # As JSON writes it in ASCII.
        ("a-tökén", r"a-t\u00f6k\u00e9n"),
        # As Python shows it, with both quotes in it.
        ('it\'s-ä-"token"', r'''it\'s-ä-"token"'''),
        # As Python shows its bytes, as a library logs a header.
        ("a-tökén", r"a-t\xc3\xb6k\xc3\xa9n"),
    ],
)
def test_a_value_is_found_within_a_text_as_written_or_as_json_writes_it(
    value: str, written: str
) -> None:
    """Each way a value is written where the router looks for it: what a server sent, what a
    model is handed, and a log record of the router's libraries (ADR 0027)."""
    secret = credentials.Secret(value)
    assert secret.within(f"said: {written}.")
    assert not secret.within("something else")


def test_a_bound_workspace_never_holds_the_router_s_vault_program(
    gateway: Installation, tmp_path: Path
) -> None:
    """An explicit binding is no exception: a run that changed the program would decide what
    the router runs to read its vault credentials, with its login to the store (ADR 0027)."""
    assert _accepted(gateway.configuration(), gateway.principal, gateway.request())
    program = gateway.repository / "tools" / "vault-field"
    program.parent.mkdir()
    program.write_text("#!/bin/sh\n")
    gateway.rewrite(
        BINDINGS_FILE, lambda bindings: bindings.update(vault={"program": str(program)})
    )
    assert _refused(gateway).code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    # A linked worktree whose commits go to a repository that holds it.
    linked = tmp_path / "linked"
    _git(gateway.repository, "worktree", "add", "-q", "-b", "side", str(linked))
    in_git = gateway.repository / ".git" / "vault-field"
    in_git.write_text("#!/bin/sh\n")
    gateway.rewrite(
        BINDINGS_FILE,
        lambda bindings: (
            bindings["projects"][0]["workspaces"][0].update(path=str(linked)),
            bindings.update(vault={"program": str(in_git)}),
        ),
    )
    refused = _refused(gateway, workspace={"cwd": str(linked)})
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    # Elsewhere: bound again.
    gateway.rewrite(
        BINDINGS_FILE,
        lambda bindings: bindings.update(vault={"program": str(vault_program(tmp_path / "bin"))}),
    )
    run = _accepted(
        gateway.configuration(), gateway.principal, gateway.request(workspace={"cwd": str(linked)})
    )
    assert run.workspace.root == str(linked)


@pytest.mark.parametrize("where", ["checkout", "repository"])
def test_a_vault_program_with_another_name_is_not_run(
    gateway: Installation, tmp_path: Path, where: str
) -> None:
    """A hard link has no path a workspace's check could compare: a program with another
    name, here made after a run was admitted, in its checkout or in the repository its commits
    go to, is not run at all (ADR 0027)."""
    program = vault_program(tmp_path / "bin")
    gateway.rewrite(
        BINDINGS_FILE, lambda bindings: bindings.update(vault={"program": str(program)})
    )
    run = _accepted(gateway.configuration(), gateway.principal, gateway.request())
    assert run.workspace.root == str(gateway.repository)
    bindings = load(gateway.directory).bindings
    assert credentials.resolve(VAULT_REFERENCE, bindings=bindings, environ={}).reveal() == (
        VAULT_VALUE
    )
    inside = gateway.repository if where == "checkout" else gateway.repository / ".git"
    os.link(program, inside / "vault-field")
    with pytest.raises(CredentialError, match=r"another name \(a hard link\)") as refused:
        credentials.resolve(VAULT_REFERENCE, bindings=bindings, environ={})
    assert str(inside) not in str(refused.value)
    assert len(vault_seen(program)) == 1


def test_an_endpoint_that_is_not_used_has_its_credential_not_read(
    gateway: Installation, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reached through the router, but in the clear to another machine: no run uses it, so
    neither readiness nor ``tools draft`` reads its credential, and its program is not run."""
    program = vault_program(tmp_path / "bin")

    def bind(bindings: dict[str, Any]) -> None:
        bindings["vault"] = {"program": str(program)}
        bindings["endpoints"][1].update(
            through_router=True,
            url="http://192.0.2.10/mcp",
            credential="vault:kv/data/team/reviewer#token",
        )

    gateway.rewrite(BINDINGS_FILE, bind)
    plain = "it is reached through the router over plain HTTP to another machine"
    problems = [str(p) for p in readiness_problems(load(gateway.directory), environ={})]
    assert f"bindings.local.yaml: endpoints/1/credential: {UNUSED}: {plain}" in problems
    name = load(gateway.directory).bindings.endpoints[1].name
    draft = ["tools", "draft", "--dir", str(gateway.directory), "--endpoint", name]
    draft += ["--capability", "read-repo"]
    assert cli.main(draft) == 1
    assert f"FAIL endpoint {name}: {UNUSED}: {plain}" in capsys.readouterr().err
    assert vault_seen(program) == []


def test_readiness_runs_the_vault_program_for_each_reference_it_may_read(
    gateway: Installation, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Readiness reads a ``vault:`` reference as its use would (ADR 0027): an endpoint reached
    through the router by the program, and one whose value would be given to another program
    (a model's key, an endpoint handed to a client) not at all."""
    program = vault_program(tmp_path / "bin", f"print({VAULT_VALUE!r}); sys.exit(2)\n")

    def bind(bindings: dict[str, Any]) -> None:
        bindings["vault"] = {"program": str(program)}
        bindings["endpoints"][1].update(
            through_router=True, credential="vault:kv/data/team/reviewer#token"
        )
        bindings["endpoints"][2]["credential"] = "vault:kv/data/team/worker#token"
        # A caller's: not an endpoint's, so not read.
        bindings["identities"][0]["credential"] = "vault:kv/data/team/caller#token"

    gateway.rewrite(BINDINGS_FILE, bind)
    problems = [str(p) for p in readiness_problems(load(gateway.directory), environ={})]
    assert f"bindings.local.yaml: identities/0/credential: {GIVEN_AWAY}" in problems
    assert (
        "bindings.local.yaml: endpoints/1/credential: the vault program exited with status 2"
        in (problems)
    )
    assert f"registry.yaml: models/3/auth/credential: {GIVEN_AWAY}" in problems
    assert f"bindings.local.yaml: endpoints/2/credential: {GIVEN_AWAY}" in problems
    assert cli.main(["config", "check", "--dir", str(gateway.directory), "--readiness"]) == 1
    captured = capsys.readouterr()
    assert "endpoints/1/credential: the vault program exited with status 2" in captured.err
    assert f"models/3/auth/credential: {GIVEN_AWAY}" in captured.err
    assert VAULT_VALUE not in captured.out + captured.err
    # The program was asked for the one it may read, by its path and field, and for no other.
    assert [seen["arguments"] for seen in vault_seen(program)] == [
        ["kv/data/team/reviewer", "token"]
    ] * 2
    # One that answers: nothing of it is said.
    program.write_text(program.read_text().replace("; sys.exit(2)", ""))
    problems = [str(p) for p in readiness_problems(load(gateway.directory), environ={})]
    assert not [problem for problem in problems if "endpoints/1" in problem]
    # One whose value no Authorization header can carry: as the connection would find it,
    # before one is made.
    program.write_text(program.read_text().replace(repr(VAULT_VALUE), repr("two words")))
    problems = [str(p) for p in readiness_problems(load(gateway.directory), environ={})]
    assert (
        f"bindings.local.yaml: endpoints/1/credential: the credential is not sent: {UNSENDABLE}"
        in (problems)
    )
    assert not [problem for problem in problems if "two words" in problem]


def test_readiness_is_about_the_machine_not_the_documents(gateway: Installation) -> None:
    snapshot = load(gateway.directory)
    problems = [str(problem) for problem in readiness_problems(snapshot, environ={})]
    assert problems == [
        f"registry.yaml: models/3/auth/credential: {GIVEN_AWAY}",
        "bindings.local.yaml: endpoints/0/credential: the credential file is missing or unreadable",
        "bindings.local.yaml: endpoints/1/credential: the reference resolves to nothing",
        "bindings.local.yaml: endpoints/2/credential: the reference resolves to nothing",
        "bindings.local.yaml: identities/0/credential: "
        "the credential file is missing or unreadable",
    ]
    gateway.rewrite(
        BINDINGS_FILE, lambda bindings: bindings["accounts"][0].update(home="/nonexistent/home")
    )
    problems = [str(p) for p in readiness_problems(load(gateway.directory), environ={})]
    assert "bindings.local.yaml: accounts/0/home: the login's home does not exist" in problems


# --- the example and the documented sources ------------------------------------------------------


def _example(tmp_path: Path) -> Path:
    """The example directory as an operator would have it: their own copy.

    The bindings are a template under another name, because the real name is a
    machine's own file and git ignores it everywhere.
    """
    directory = tmp_path / "config"
    assert not (ROOT / "examples/config" / BINDINGS_FILE).exists()
    for path in (ROOT / "examples/config").iterdir():
        name = path.name.replace(".example", "")
        _write(directory / name, path.read_text(encoding="utf-8"))
    return directory


def test_the_example_configuration_loads(tmp_path: Path) -> None:
    snapshot = load(_example(tmp_path))
    assert snapshot.unusable() == {}
    assert [entry.id for entry in snapshot.registry.models if entry.enabled] == [
        "claude-sonnet",
        "gpt-codex",
    ]
    # Nothing to resolve from a store; /home/me is nobody's home on this machine.
    missing = {problem.where for problem in readiness_problems(snapshot, environ={})}
    assert missing == {"accounts/0/home", "accounts/1/home"}
    # Out of the box a task done in one step is reviewed from high risk only; a split task
    # is reviewed whatever its risk (ADR 0022).
    assert snapshot.trusted.review_from is RiskLevel.HIGH
    assert snapshot.trusted.version == "3"


def test_the_example_project_narrows_the_example_policy(tmp_path: Path) -> None:
    directory = _example(tmp_path)
    repository = tmp_path / "example"
    repository.mkdir()
    _git(repository, "init", "-q", "-b", "main")
    example = ROOT / "examples/project"
    _commit(
        repository,
        {
            name: (example / name).read_text(encoding="utf-8")
            for name in (PROJECT_FILE, POLICY_FILE)
        },
    )
    bindings = yaml.safe_load((directory / BINDINGS_FILE).read_text(encoding="utf-8"))
    bindings["projects"][0]["workspaces"][0]["path"] = str(repository)
    bindings["state_dir"] = str(tmp_path / "state")
    _write(directory / BINDINGS_FILE, bindings)

    configuration = Configuration(ConfigStore(directory, MemoryVersionLog()))
    me = Principal(id="me", tenant="home", auth="local_process")
    run = configuration.authorize(me, project="example", mode=Mode.EXECUTE, cwd=str(repository))
    assert run.policy.max_sensitivity is Sensitivity.INTERNAL
    # The project starts review earlier than the operator's floor, as a project may.
    assert run.policy.review_from is RiskLevel.LOW
    assert run.eligibility(Sensitivity.INTERNAL, INTERACTIVE).eligible_models == (
        "claude-sonnet",
        "gpt-codex",
    )


def test_every_verified_mode_names_a_source_the_documentation_lists(tmp_path: Path) -> None:
    """What an installation enables rests on a page somebody read, and the page is on record."""
    documented = (ROOT / "docs/use-modes.md").read_text(encoding="utf-8")
    snapshot = load(_example(tmp_path))
    sources = {
        terms.source
        for entry in snapshot.registry.models
        for terms in entry.use_modes
        if terms.status == "verified"
    }
    assert sources and all(source is not None and f"<{source}>" in documented for source in sources)
    for entry in snapshot.registry.models:
        if entry.auth.mode == "native_subscription":
            assert not entry.allows(UseMode.UNATTENDED)


def test_a_qualification_can_be_limited_to_kinds_of_work(tmp_path: Path) -> None:
    registry = load(_example(tmp_path)).registry
    kimi, claude = registry.get("kimi-api"), registry.get("claude-sonnet")
    assert kimi is not None and claude is not None
    implementer, low = Role.IMPLEMENTER, RiskLevel.LOW
    assert kimi.qualified(implementer, low, "docs")
    assert not kimi.qualified(implementer, low, "terraform")
    assert not kimi.qualified(implementer, RiskLevel.MEDIUM, "docs")
    # While the kind of work is not known, a limited qualification does not count.
    assert not kimi.qualified(implementer, low) and not kimi.qualified(implementer)
    # No class named: the qualification covers every kind of work.
    assert claude.qualified(Role.REVIEWER, RiskLevel.HIGH, "terraform")
    assert claude.qualified(Role.REVIEWER, RiskLevel.HIGH)
    assert not claude.qualified(Role.REVIEWER, RiskLevel.CRITICAL)


# --- command line -----------------------------------------------------------------------------


def test_config_check_shows_the_installation(
    gateway: Installation, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["config", "check", "--dir", str(gateway.directory)]) == 0
    output = capsys.readouterr().out
    assert "registry        version 2026.12.1" in output
    assert "configuration valid, 0 readiness problem(s)" in output
    lines = {line.split()[0]: line for line in output.splitlines() if line.startswith("  ")}
    assert lines["claude-sonnet"].endswith("usable")
    assert lines["gemini-cli"].endswith("disabled")
    assert not (gateway.state / VERSION_LOG_FILE).exists()

    assert cli.main(["config", "check", "--dir", str(gateway.directory), "--readiness"]) == 1
    assert GIVEN_AWAY in capsys.readouterr().err


def _without_jira_read(trusted: dict[str, Any]) -> None:
    trusted["tools"] = [rule for rule in trusted["tools"] if rule["tools"] != ["getJiraIssue"]]


def _search_of_every_root(trusted: dict[str, Any]) -> None:
    for rule in trusted["tools"]:
        if "find" in rule["tools"]:
            rule["scope"] = {"kind": "openviking"}


@pytest.mark.parametrize(
    ("document", "change", "said"),
    [
        (
            BINDINGS_FILE,
            lambda bindings: bindings["endpoints"][0].update(profiles=["planner", "worker"]),
            "context/jira/0/endpoint: context reader 'Atlassian__getJiraIssue': endpoint "
            "'own-gateway' is not bound for the router",
        ),
        (
            BINDINGS_FILE,
            lambda bindings: bindings["context"]["jira"][0].update(endpoint="elsewhere"),
            "context/jira/0/endpoint: context reader 'Atlassian__getJiraIssue': endpoint "
            "'elsewhere' is not bound for the router",
        ),
        (
            BINDINGS_FILE,
            lambda bindings: bindings["context"]["jira"][0].update(
                tool="Atlassian__searchJiraIssuesUsingJql"
            ),
            "context: context readers: 'Atlassian__searchJiraIssuesUsingJql' is not held to the "
            "jira grant by its argument 'issueIdOrKey' in the trusted policy",
        ),
        (
            BINDINGS_FILE,
            # Every site is checked at load, not only the first.
            lambda bindings: bindings["context"]["jira"].append(
                {
                    "endpoint": "own-gateway",
                    "tool": "Atlassian__searchJiraIssuesUsingJql",
                    "arguments": {"cloudId": "other.atlassian.net"},
                    "projects": ["OTHER"],
                }
            ),
            "context: context readers: 'Atlassian__searchJiraIssuesUsingJql' is not held to the "
            "jira grant by its argument 'issueIdOrKey' in the trusted policy",
        ),
        (
            TRUSTED_POLICY_FILE,
            _without_jira_read,
            "context: context readers: 'Atlassian__getJiraIssue' is not classified as a read in "
            "the trusted policy",
        ),
        (
            TRUSTED_POLICY_FILE,
            _search_of_every_root,
            "context: context readers: 'openviking__find' is not held to the openviking grant by "
            "its argument 'target_uri' in the trusted policy",
        ),
        (
            BINDINGS_FILE,
            lambda bindings: bindings["endpoints"][0].update(
                url="http://127.0.0.1:8180/groups/tickets/mcp"
            ),
            "context/jira/0/endpoint: context reader 'Atlassian__getJiraIssue': endpoint "
            "'own-gateway' is not used: it is a group endpoint of a gateway: its credential "
            "reaches everything the gateway serves at the default endpoint, and a group can "
            "show a tool under another name. Bind the gateway's default endpoint (/mcp)",
        ),
        (
            BINDINGS_FILE,
            lambda bindings: bindings["endpoints"][0].update(server="tickets"),
            "context/jira/0/endpoint: context reader 'Atlassian__getJiraIssue': endpoint "
            "'own-gateway' is server 'tickets' alone, and serves no tool of another",
        ),
        (
            BINDINGS_FILE,
            lambda bindings: [
                one.update(profiles=["planner", "reviewer", "worker"])
                for one in bindings["endpoints"]
            ],
            (
                "context/jira/0/endpoint: context reader 'Atlassian__getJiraIssue': endpoint "
                "'own-gateway' is not bound for the router",
                "context/openviking: context reader 'openviking__find': no endpoint bound for "
                "the router can serve it",
                "context/openviking: context reader 'openviking__read': no endpoint bound for "
                "the router can serve it",
            ),
        ),
        (
            BINDINGS_FILE,
            lambda bindings: bindings["endpoints"][0].update(credential="native:alice-claude"),
            "context/jira/0/endpoint: context reader 'Atlassian__getJiraIssue': endpoint "
            "'own-gateway' is not used: its credential is a native login, which the router "
            "never reads",
        ),
        (
            BINDINGS_FILE,
            lambda bindings: bindings["endpoints"][0].update(credential="keyring:alice/jira"),
            "context/jira/0/endpoint: context reader 'Atlassian__getJiraIssue': endpoint "
            "'own-gateway' is not used: its credential is a keyring: reference, which the "
            "router cannot read",
        ),
        (
            BINDINGS_FILE,
            lambda bindings: [
                bindings.pop("vault"),
                bindings["endpoints"][0].update(credential="vault:kv/data/alice/jira#token"),
            ],
            (
                "context/jira/0/endpoint: context reader 'Atlassian__getJiraIssue': endpoint "
                "'own-gateway' is not used: its credential is a vault: reference, and no vault "
                "program is bound",
                "context/openviking: context reader 'openviking__find': no endpoint bound for "
                "the router can serve it",
                "context/openviking: context reader 'openviking__read': no endpoint bound for "
                "the router can serve it",
            ),
        ),
        (
            BINDINGS_FILE,
            lambda bindings: bindings["endpoints"][0].update(credential="vault:kv/review"),
            "context/jira/0/endpoint: context reader 'Atlassian__getJiraIssue': endpoint "
            "'own-gateway' is not used: its credential is not one a vault program is asked "
            "for: a vault reference names its field: vault:<path>#<field>",
        ),
    ],
    ids=[
        "endpoint-not-the-router-s",
        "endpoint-not-bound",
        "a-search-for-a-read",
        "a-search-for-a-read-on-a-second-site",
        "read-not-classified",
        "search-without-its-root",
        "endpoint-a-gateway-s-group",
        "endpoint-of-another-server",
        "openviking-through-no-endpoint",
        "credential-a-native-login",
        "credential-of-a-store-never-read",
        "credential-of-vault-with-no-program",
        "credential-of-vault-without-its-field",
    ],
)
def test_context_readers_that_cannot_read_are_refused_by_config_check(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    document: str,
    change: Callable[[dict[str, Any]], None],
    said: str | tuple[str, ...],
) -> None:
    """Readers the trusted policy does not hold to the grant, or on an endpoint the router's
    own profile cannot read them through (not bound for it, one the broker never uses, a
    direct endpoint of another server), make the configuration invalid: ``config check`` says
    so, not the first run that names an issue (ADR 0028)."""
    own = _install(tmp_path / "own", "laptop-own-sources.yaml", "alice")
    own.rewrite(
        TRUSTED_POLICY_FILE,
        lambda trusted: trusted.update(_fixture("TrustedPolicy", "acme-every-source.yaml")),
    )
    assert cli.main(["config", "check", "--dir", str(own.directory)]) == 0
    capsys.readouterr()
    own.rewrite(document, change)
    assert cli.main(["config", "check", "--dir", str(own.directory)]) == 1
    lines = (said,) if isinstance(said, str) else said
    assert capsys.readouterr().err.splitlines() == [f"FAIL {BINDINGS_FILE}: {one}" for one in lines]


def test_openviking_readers_that_may_read_no_document_need_no_endpoint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """With ``resources: 0`` nothing is searched or read (``Readers.check``): no endpoint is
    asked for them either."""
    own = _install(tmp_path / "own", "laptop-own-sources.yaml", "alice")
    own.rewrite(
        TRUSTED_POLICY_FILE,
        lambda trusted: trusted.update(_fixture("TrustedPolicy", "acme-every-source.yaml")),
    )

    def unserved(bindings: dict[str, Any]) -> None:
        # Jira through a direct endpoint, and OpenViking through none of the router's.
        bindings["endpoints"][0].update(server="Atlassian")
        bindings["endpoints"][1].update(profiles=["planner", "reviewer", "worker"])

    own.rewrite(BINDINGS_FILE, unserved)
    assert cli.main(["config", "check", "--dir", str(own.directory)]) == 1
    capsys.readouterr()
    # No document to read, or no search to find one with: nothing is asked of OpenViking.
    for limit in ("resources", "searches"):
        own.rewrite(
            BINDINGS_FILE, lambda b, limit=limit: b["context"]["openviking"].update({limit: 0})
        )
        assert cli.main(["config", "check", "--dir", str(own.directory)]) == 0, capsys.readouterr()
        own.rewrite(BINDINGS_FILE, lambda b, limit=limit: b["context"]["openviking"].pop(limit))
        assert cli.main(["config", "check", "--dir", str(own.directory)]) == 1
        capsys.readouterr()


def test_an_endpoint_address_that_cannot_be_read_is_refused_at_load(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Refused by ``config check`` and by a reload, which keeps the configuration it had, rather
    than raised where the address is first read."""
    own = _install(tmp_path / "own", "laptop-own-sources.yaml", "alice")
    own.rewrite(
        TRUSTED_POLICY_FILE,
        lambda trusted: trusted.update(_fixture("TrustedPolicy", "acme-every-source.yaml")),
    )
    store = own.store()
    before = store.current
    for url in (
        "http://[::1:8180/mcp",
        "http://127.0.0.1:99999/mcp",
        # No host: nothing to connect to, whatever the port.
        "https:///mcp",
        "https://:443/mcp",
    ):
        own.rewrite(
            BINDINGS_FILE, lambda bindings, url=url: bindings["endpoints"][0].update(url=url)
        )
        assert cli.main(["config", "check", "--dir", str(own.directory)]) == 1
        assert "cannot be read as a host and a port" in capsys.readouterr().err
        reload = store.reload()
        assert not reload.applied and reload.problems
        assert store.current is before


def test_config_check_refuses_without_echoing_the_document(
    gateway: Installation, capsys: pytest.CaptureFixture[str]
) -> None:
    gateway.rewrite(
        REGISTRY_FILE,
        lambda registry: registry["models"][3]["auth"].update(credential="sk-live-51Habcdef"),
    )
    assert cli.main(["config", "check", "--dir", str(gateway.directory)]) == 1
    captured = capsys.readouterr()
    assert "FAIL registry.yaml: models/3/auth/credential" in captured.err
    assert "sk-live" not in captured.err + captured.out


def test_config_project_shows_what_a_run_would_be_pinned_to(
    gateway: Installation, capsys: pytest.CaptureFixture[str]
) -> None:
    arguments = ["config", "project", "infra", "--dir", str(gateway.directory)]
    workspace = ["--workspace", str(gateway.repository)]
    assert cli.main([*arguments, *workspace]) == 0
    output = capsys.readouterr().out
    assert "registry 2026.12.1, trusted policy 3, project 1, project policy 1" in output
    assert "claude-sonnet            eligible" in output
    assert "kimi-coder               excluded (manufacturer)" in output

    assert cli.main([*arguments, "--workspace", str(gateway.directory)]) == 1
    assert "refused: workspace_not_authorized" in capsys.readouterr().out
    assert cli.main(["config", "project", "payroll", "--dir", str(gateway.directory), *workspace])
    assert "refused: project_not_authorized" in capsys.readouterr().out


def _check(index: int, **fields: Any) -> Callable[[dict[str, Any]], None]:
    return lambda document: document["checks"][index].update(fields)


def _floor(**fields: Any) -> Callable[[dict[str, Any]], None]:
    return lambda document: document["risk_floors"][0].update(fields)


def _twice(document: dict[str, Any]) -> None:
    document["repositories"][0]["id"] = CANARY
    document["repositories"].append(copy.deepcopy(document["repositories"][0]))


@pytest.mark.parametrize(
    ("name", "change", "said"),
    [
        (
            PROJECT_FILE,
            lambda document: document["repositories"][0]["required_checks"].append(CANARY),
            "repositories: item 1 requires undefined checks (required_checks: item 4)",
        ),
        (
            PROJECT_FILE,
            _check(0, id=CANARY, ci_job=f"{CANARY}:job"),
            "checks/0: Value error, a check is either an argument vector or a CI job",
        ),
        (
            PROJECT_FILE,
            _check(0, id=CANARY, ci_definition=[f"{CANARY}.yml"]),
            "a CI job names the files that define it, a local check has none",
        ),
        (
            PROJECT_FILE,
            _check(2, id=CANARY, ci_definition=[f"../{CANARY}.yml"]),
            "checks/2: Value error, a check has a definition path outside the repository",
        ),
        (PROJECT_FILE, _twice, "repository and check ids must be unique"),
        (
            PROJECT_FILE,
            lambda document: document.update({f"{CANARY}_key": f"{CANARY}-value"}),
            "(unknown field)",
        ),
        (
            PROJECT_FILE,
            lambda document: document["repositories"][0].update(remote=f"https://{CANARY}@x/y"),
            "repositories/0/remote",
        ),
        (
            PROJECT_FILE,
            lambda document: document["context"].update(
                openviking_roots=[f"viking://resources/{CANARY}/"]
            ),
            "context.openviking_roots: item 1 is outside the grant",
        ),
        (
            PROJECT_FILE,
            lambda document: document.update(project=CANARY),
            "names another project than 'infra', bound here",
        ),
        (
            POLICY_FILE,
            _floor(id=CANARY, paths=[], keywords=[]),
            "risk_floors/0: Value error, a risk floor matches nothing",
        ),
        (
            POLICY_FILE,
            _floor(id=CANARY, paths=[f"../{CANARY}/**"]),
            "risk_floors/0: Value error, a risk floor has a path outside the repository",
        ),
        (
            POLICY_FILE,
            lambda document: document.update(allowed_manufacturers=[CANARY]),
            "allowed_manufacturers: item 1 is outside the ceiling",
        ),
        (
            POLICY_FILE,
            lambda document: document["profiles"][0].update(capabilities=[CANARY, CANARY]),
            "profiles/0: Value error, profile 'reviewer' lists a capability twice",
        ),
        (
            POLICY_FILE,
            lambda document: document.update(max_sensitivity=CANARY),
            "max_sensitivity",
        ),
        (
            POLICY_FILE,
            lambda document: document.update(project=CANARY),
            "policy.yaml: project: names another project than 'infra', bound here",
        ),
    ],
)
def test_a_refusal_of_a_project_repeats_nothing_of_its_documents(
    gateway: Installation,
    capsys: pytest.CaptureFixture[str],
    name: str,
    change: Callable[[dict[str, Any]], None],
    said: str,
) -> None:
    """A repository's documents are written by whoever can push to it.

    What the router says about them is read by the caller's agent and ends up
    in logs and tickets, so it names places and rules and no values: not an
    identifier, not a key, not a path.
    """
    files = _project_files()
    files[name]["version"] = "9"
    change(files[name])
    _commit(gateway.repository, files)
    arguments = ["config", "project", "infra", "--dir", str(gateway.directory)]
    assert cli.main([*arguments, "--workspace", str(gateway.repository)]) == 1
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "refused: invalid_configuration" in output
    assert said in output
    assert CANARY not in output


def test_a_rule_that_quotes_a_repositorys_document_is_not_passed_on() -> None:
    """The second line: a rule that names a value says so only for an operator's document."""
    registry = _fixture("ModelRegistry", "three-manufacturers.yaml")
    registry["models"][0].update(id=CANARY, fallback=[CANARY])
    with pytest.raises(ConfigError) as own:
        parse(ModelRegistry, registry, REGISTRY_FILE)
    assert f"model '{CANARY}' has a duplicate or self fallback" in str(own.value)
    with pytest.raises(ConfigError) as foreign:
        parse(ModelRegistry, registry, REGISTRY_FILE, foreign=True)
    assert CANARY not in str(foreign.value)
    assert _problems(foreign.value)[0] == (
        "registry.yaml: models/0: a rule of the contract is not met"
    )


def test_config_directory_comes_from_the_environment(
    gateway: Installation, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AGENT_ROUTER_CONFIG_DIR", str(gateway.directory))
    assert cli.main(["config", "check"]) == 0
    monkeypatch.setenv("AGENT_ROUTER_CONFIG_DIR", str(gateway.directory / "missing"))
    assert cli.main(["config", "check"]) == 1
    assert "missing or unreadable" in capsys.readouterr().err
    assert os.environ["AGENT_ROUTER_CONFIG_DIR"].endswith("missing")


# --- a project the operator keeps: every repository below a directory (ADR 0019) --------------


def _every_repository(base: Path) -> tuple[Installation, Path]:
    """An installation whose project is bound by a directory of the operator's.

    The repository below it commits nothing of the router; the project's documents
    are the operator's files in ``<tree>/.agent-router/``.
    """
    tree = base / "tree"
    repository = tree / "src" / "infra-live"
    repository.mkdir(parents=True)
    tree.chmod(0o755)
    _git(repository, "init", "-q", "-b", "master")
    _commit(repository, {"README.md": "nothing of the router here\n"}, "start")
    installation = _install(base, "gateway.yaml", "alice", repository)
    installation.rewrite(
        BINDINGS_FILE,
        lambda bindings: bindings["projects"][0].update(
            workspaces=[{"repository": "infra-live", "under": str(tree)}]
        ),
    )
    for name, document in _project_files().items():
        _write(tree / name, document)
    return installation, tree


def _head(repository: Path) -> str:
    return _git(repository, "rev-parse", "HEAD")


def test_a_directory_of_the_operators_binds_every_repository_below_it(tmp_path: Path) -> None:
    installation, tree = _every_repository(tmp_path)
    other = tree / "customers" / "dns"
    other.mkdir(parents=True)
    _git(other, "init", "-q", "-b", "main")
    _commit(other, {"zone.txt": "example\n"})
    (other / "deep").mkdir()

    configuration = installation.configuration()
    for repository, cwd in (
        (installation.repository, installation.repository),
        (other, other / "deep"),
    ):
        run = configuration.pin(
            installation.principal, installation.request(workspace={"cwd": str(cwd)})
        )
        assert run.workspace.model_dump() == {
            "repository": "infra-live",
            "root": str(repository),
            "base_revision": _head(repository),
        }
        assert (run.versions.project_config, run.versions.project_policy) == ("1", "1")
        assert run.policy.max_sensitivity is Sensitivity.INTERNAL


def test_a_repository_below_the_directory_that_commits_its_own_project_is_not_its_workspace(
    tmp_path: Path,
) -> None:
    installation, _ = _every_repository(tmp_path)
    assert installation.configuration().pin(installation.principal, installation.request())
    # A repository that commits documents of its own speaks for itself: it is a project of its
    # own, never a workspace of the operator's project whose checks would replace its own.
    _commit(
        installation.repository,
        {
            PROJECT_FILE: {**_fixture("ProjectConfig", "infra.yaml"), "project": "payroll"},
            POLICY_FILE: {**_fixture("ProjectPolicy", "infra-inherit.yaml"), "version": "9"},
        },
    )
    assert _refused(installation).code is ErrorCode.WORKSPACE_NOT_AUTHORIZED


def test_a_commit_that_adds_the_repository_s_own_project_while_it_is_pinned_is_not_pinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The commit judged to have no documents of its own is the commit the run starts from."""
    from agent_router.config import resolve

    installation, _ = _every_repository(tmp_path)
    head_of = resolve.head
    before = _head(installation.repository)

    def committed_after(root: str) -> str:
        found = head_of(root)
        _commit(
            installation.repository,
            {PROJECT_FILE: {**_fixture("ProjectConfig", "infra.yaml"), "project": "payroll"}},
        )
        return found

    monkeypatch.setattr(resolve, "head", committed_after)
    run = installation.configuration().pin(installation.principal, installation.request())
    assert run.workspace.base_revision == before


def test_a_checkout_another_project_binds_by_its_path_is_that_project_s(tmp_path: Path) -> None:
    """Two projects over one checkout: the one that binds it by its path has it, for every
    caller, whatever project a request names."""
    installation, _ = _every_repository(tmp_path)
    installation.rewrite(
        TRUSTED_POLICY_FILE,
        lambda trusted: trusted["grants"].append(
            {**copy.deepcopy(trusted["grants"][0]), "project": "payroll"}
        ),
    )
    installation.rewrite(
        BINDINGS_FILE,
        lambda bindings: bindings["projects"].append(
            {
                "project": "payroll",
                "workspaces": [{"repository": "infra-live", "path": str(installation.repository)}],
            }
        ),
    )
    assert _refused(installation).code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    # A checkout beside it, which no project binds by its path, is still the operator's.
    beside = installation.repository.parent / "beside"
    beside.mkdir()
    _git(beside, "init", "-q", "-b", "master")
    _commit(beside, {"README.md": "x\n"})
    run = installation.configuration().pin(
        installation.principal, installation.request(workspace={"cwd": str(beside)})
    )
    assert run.operators and run.workspace.root == str(beside)


def _group_writable_policy(tree: Path) -> None:
    (tree / POLICY_FILE).chmod(0o664)


def _group_writable_directory(tree: Path) -> None:
    (tree / ".agent-router").chmod(0o775)


def _policy_by_link(tree: Path) -> None:
    policy = tree / POLICY_FILE
    copy_of = tree / "policy-copy.yaml"
    copy_of.write_bytes(policy.read_bytes())
    policy.unlink()
    policy.symlink_to(copy_of)


def _directory_by_link(tree: Path) -> None:
    real = tree / "elsewhere"
    (tree / ".agent-router").rename(real)
    (tree / ".agent-router").symlink_to(real)


def _no_policy(tree: Path) -> None:
    (tree / POLICY_FILE).unlink()


def _directory_in_a_repository(tree: Path) -> None:
    _git(tree.parent, "init", "-q", "-b", "master")


def _documents_in_a_repository(tree: Path) -> None:
    # The usual dotfiles layout: the directory above is in no repository, the documents are.
    _git(tree / ".agent-router", "init", "-q", "-b", "master")


def test_a_repository_that_cannot_be_asked_about_is_no_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether ``.git`` is there cannot be asked: no answer is not "no", for root too."""
    installation, _ = _every_repository(tmp_path)
    asked = os.stat

    def unsearchable(path: Any, *more: Any, **named: Any) -> os.stat_result:
        if path == ".git" and named.get("dir_fd") is not None:
            raise PermissionError(13, "Permission denied")
        return asked(path, *more, **named)

    monkeypatch.setattr(git_reader.os, "stat", unsearchable)
    refused = _refused(installation)
    assert refused.code is ErrorCode.INVALID_CONFIGURATION
    assert "whether it lies in a repository cannot be told" in " ".join(
        str(one) for one in refused.problems
    )


def test_files_that_only_share_git_s_names_are_no_repository(tmp_path: Path) -> None:
    installation, tree = _every_repository(tmp_path)
    for name in ("HEAD", "objects", "refs"):
        (tree / name).write_text("inventory\n")
    assert installation.configuration().pin(installation.principal, installation.request())
    (tree / "objects").unlink()
    (tree / "refs").unlink()
    (tree / "objects").mkdir()
    (tree / "refs").mkdir()
    refused = _refused(installation)
    assert "it lies in a repository" in " ".join(str(one) for one in refused.problems)


@pytest.mark.parametrize("linked", ["objects", "refs"])
def test_a_git_directory_whose_storage_is_a_link_is_one(tmp_path: Path, linked: str) -> None:
    """Git follows a link to its object or ref storage, so the check does too."""
    installation, tree = _every_repository(tmp_path)
    storage = tmp_path / "storage"
    (tree / "HEAD").write_text("ref: refs/heads/master\n")
    for name in ("objects", "refs"):
        (storage / name).mkdir(parents=True)
        if name == linked:
            (tree / name).symlink_to(storage / name)
        else:
            (tree / name).mkdir()
    found = subprocess.run(
        ["git", "rev-parse", "--absolute-git-dir"],
        cwd=tree / "src",
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"},
    )
    assert found.stdout.strip() == str(tree), found.stderr
    refused = _refused(installation)
    assert "it lies in a repository" in " ".join(str(one) for one in refused.problems)


def test_both_missing_documents_are_named(tmp_path: Path) -> None:
    installation, tree = _every_repository(tmp_path)
    (tree / PROJECT_FILE).unlink()
    (tree / POLICY_FILE).unlink()
    problems = " ".join(str(one) for one in _refused(installation).problems)
    assert f"{PROJECT_FILE}: (file): missing" in problems
    assert f"{POLICY_FILE}: (file): missing" in problems


@pytest.mark.parametrize(
    ("spoil", "message"),
    [
        (_group_writable_policy, ".agent-router/policy.yaml: (file): writable by group or others"),
        (_group_writable_directory, "(directory): writable by group or others"),
        (_policy_by_link, ".agent-router/policy.yaml: (file): a symbolic link"),
        (_directory_by_link, "(directory): no directory .agent-router of its own there"),
        (_no_policy, ".agent-router/policy.yaml: (file): missing or unreadable"),
        (_directory_in_a_repository, "(directory): it lies in a repository"),
        (_documents_in_a_repository, "(directory): it lies in a repository"),
    ],
)
def test_the_documents_of_an_operators_project_are_the_operators_own(
    tmp_path: Path, spoil: Callable[[Path], None], message: str
) -> None:
    installation, tree = _every_repository(tmp_path)
    spoil(tree)
    refused = _refused(installation)
    assert refused.code is ErrorCode.INVALID_CONFIGURATION
    assert message in " ".join(str(problem) for problem in refused.problems)


def test_only_a_repository_below_the_directory_is_a_workspace_of_it(tmp_path: Path) -> None:
    installation, tree = _every_repository(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    _git(outside, "init", "-q", "-b", "master")
    _commit(outside, {"README.md": "x\n"})
    # A run's own repository, in the router's state directory below the operator's directory.
    state = tree / "state"
    installation.rewrite(BINDINGS_FILE, lambda bindings: bindings.update(state_dir=str(state)))
    owned = state / "runs" / "run_x"
    owned.mkdir(parents=True)
    _git(owned, "init", "-q", "-b", "master")
    _commit(owned, {"README.md": "x\n"})
    # The directory itself, outside of every repository.
    for cwd in (outside, owned, tree):
        refused = _refused(installation, workspace={"cwd": str(cwd)})
        assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    # A state directory named through a link is the same directory.
    (tmp_path / "state-link").symlink_to(state)
    installation.rewrite(
        BINDINGS_FILE, lambda bindings: bindings.update(state_dir=str(tmp_path / "state-link"))
    )
    refused = _refused(installation, workspace={"cwd": str(owned)})
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED


def test_a_directory_named_through_a_link_binds_nothing_and_says_why(tmp_path: Path) -> None:
    """Who controls a link's name, and the directories above it, is not shown by the walk to
    the directory it leads to: a directory is bound by its real path."""
    installation, tree = _every_repository(tmp_path)
    store = installation.store()
    configuration = Configuration(store)
    run = configuration.pin(installation.principal, installation.request())
    (tmp_path / "tree-link").symlink_to(tree)
    installation.rewrite(
        BINDINGS_FILE,
        lambda bindings: bindings["projects"][0].update(
            workspaces=[{"repository": "infra-live", "under": str(tmp_path / "tree-link")}]
        ),
    )
    refused = _refused(installation)
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED
    assert f"{tmp_path / 'tree-link'} is named through a link" in str(refused)
    assert store.reload().applied
    assert configuration.refresh(run) is None


def _identity_of(run: Any, request: TaskRequest, number: int = 0) -> RunIdentity:
    run_id = f"run_{number:032x}"
    return RunIdentity(
        contract_version="1",
        run_id=run_id,
        principal=run.principal,
        project=run.accepted.project,
        workspace=run.workspace,
        mode=run.mode,
        config_versions=run.versions,
        request_fingerprint="sha256:" + "0" * 64,
        idempotency_key=request.idempotency_key,
        lineage=Lineage(root_run_id=run_id, depth=0),
        created_at=NOW,
    )


def _versioned(tree: Path, version: str, budget: str = "0.50") -> None:
    _write(tree / PROJECT_FILE, {**_fixture("ProjectConfig", "infra.yaml"), "version": version})
    _write(
        tree / POLICY_FILE,
        {
            **_fixture("ProjectPolicy", "infra-narrowing.yaml"),
            "version": version,
            "budget": {"max_cost_usd": budget, "max_agent_runs": 2, "max_parallel": 1},
        },
    )


def test_a_run_of_an_operators_project_keeps_the_documents_it_was_accepted_under(
    tmp_path: Path,
) -> None:
    installation, tree = _every_repository(tmp_path)
    configuration = Configuration(installation.store())
    request = installation.request()
    first = _accepted(configuration, installation.principal, request)
    accepted = _identity_of(first, request, 1)
    assert configuration.restore(accepted, first.repository).definition == first.definition

    # The operator raises the version while the run waits in the queue: the run is restored
    # under what it was accepted under, a new run under the new documents.
    _versioned(tree, "2")
    second = _accepted(configuration, installation.principal, request)
    assert (second.versions.project_config, second.versions.project_policy) == ("2", "2")
    again = configuration.restore(accepted, first.repository)
    assert again.definition == first.definition and again.versions == first.versions
    assert configuration.restore(
        _identity_of(second, request, 2), second.repository
    ).definition == (second.definition)
    assert configuration.refresh(again) is not None

    # What was kept is held to its digests: changed, it is not the run's any more.
    for kept in (installation.state / "project-documents").glob("*.pair"):
        header, sizes, rest = kept.read_bytes().split(b"\n", 2)
        size = int(sizes.split()[0])
        policy = yaml.safe_load(rest[size:])
        policy["budget"] = {"max_cost_usd": "99.00", "max_agent_runs": 2, "max_parallel": 1}
        changed = yaml.safe_dump(policy).encode()
        kept.write_bytes(b"%s\n%d %d\n%s%s" % (header, size, len(changed), rest[:size], changed))
    with pytest.raises(Refused) as refused:
        configuration.restore(accepted, first.repository)
    assert refused.value.code is ErrorCode.INVALID_CONFIGURATION


def test_a_run_whose_versions_this_router_never_recorded_is_not_restored(tmp_path: Path) -> None:
    installation, _ = _every_repository(tmp_path)
    request = installation.request()
    run = installation.configuration().pin(installation.principal, request)
    # Another router's log: the versions are not known to stand for anything here.
    with pytest.raises(Refused) as refused:
        installation.configuration().restore(_identity_of(run, request), run.repository)
    assert refused.value.code is ErrorCode.INVALID_CONFIGURATION
    assert "not recorded as accepted" in " ".join(str(one) for one in refused.value.problems)


def test_a_workspace_no_longer_bound_is_refused_before_anything_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.config import resolve

    installation, _ = _every_repository(tmp_path)
    store = installation.store()
    configuration = Configuration(store)
    request = installation.request()
    run = configuration.pin(installation.principal, request)
    installation.rewrite(
        BINDINGS_FILE,
        lambda bindings: bindings["projects"][0].update(
            workspaces=[{"repository": "infra-live", "under": str(tmp_path / "other")}]
        ),
    )
    assert store.reload().applied

    def unread(*_: object) -> None:
        raise AssertionError("no reader is asked for an unbound workspace")

    for reader in ("read_definition", "read_operator_definition", "kept_operator_definition"):
        monkeypatch.setattr(resolve, reader, unread)
    assert configuration.refresh(run) is None
    with pytest.raises(Refused) as refused:
        configuration.restore(_identity_of(run, request), run.repository)
    assert refused.value.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED


def test_a_checkout_that_moved_after_it_was_accepted_is_not_the_one_bound(
    tmp_path: Path,
) -> None:
    installation, tree = _every_repository(tmp_path)
    configuration = Configuration(installation.store())
    request = installation.request()
    run = configuration.pin(installation.principal, request)
    installation.repository.rename(tree / "src" / "moved")
    assert configuration.refresh(run) is None
    with pytest.raises(Refused) as refused:
        configuration.restore(_identity_of(run, request), run.repository)
    assert refused.value.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED


def test_a_run_does_not_change_where_its_documents_come_from(tmp_path: Path) -> None:
    installation, _ = _every_repository(tmp_path)
    store = installation.store()
    configuration = Configuration(store)
    request = installation.request()
    run = configuration.pin(installation.principal, request)
    # The same checkout, now bound by its path: its documents would be its own commits.
    installation.rewrite(
        BINDINGS_FILE,
        lambda bindings: bindings["projects"][0].update(
            workspaces=[{"repository": "infra-live", "path": str(installation.repository)}]
        ),
    )
    assert store.reload().applied
    assert configuration.refresh(run) is None
    with pytest.raises(Refused):
        configuration.restore(_identity_of(run, request), run.repository)


def test_a_pin_takes_a_pair_of_documents_that_held_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installation, tree = _every_repository(tmp_path)
    read_at = git_reader.read_at
    reads: list[str] = []

    def updated_between(directory: int, name: str, document: str, *more: Any) -> bytes:
        data = read_at(directory, name, document, *more)
        reads.append(name)
        if reads == ["project.yaml"]:
            # The operator's update lands between the two files: (1, 1) to (2, 1) to (2, 2).
            _versioned(tree, "2")
        return data

    monkeypatch.setattr(git_reader, "read_at", updated_between)
    run = installation.configuration().pin(installation.principal, installation.request())
    assert (run.versions.project_config, run.versions.project_policy) == ("2", "2")


def test_documents_that_keep_changing_are_refused_to_be_asked_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installation, tree = _every_repository(tmp_path)
    read_at = git_reader.read_at
    versions = iter(range(2, 100))

    def always_moving(directory: int, name: str, document: str, *more: Any) -> bytes:
        data = read_at(directory, name, document, *more)
        if name == "policy.yaml":
            _versioned(tree, str(next(versions)))
        return data

    monkeypatch.setattr(git_reader, "read_at", always_moving)
    refused = _refused(installation)
    assert refused.code is ErrorCode.INVALID_CONFIGURATION
    assert "changed while they were read" in " ".join(str(one) for one in refused.problems)


def test_a_link_on_the_way_to_the_documents_is_not_followed(tmp_path: Path) -> None:
    _, tree = _every_repository(tmp_path)
    (tmp_path / "tree-link").symlink_to(tree)
    with pytest.raises(ConfigError) as refused:
        git_reader.read_operator_definition(str(tmp_path / "tree-link"), "a" * 40)
    assert "on the way there is a link" in " ".join(_problems(refused.value))


def test_a_directory_that_resolves_to_the_root_binds_nothing(tmp_path: Path) -> None:
    installation, _ = _every_repository(tmp_path)
    (tmp_path / "everything").symlink_to("/")
    installation.rewrite(
        BINDINGS_FILE,
        lambda bindings: bindings["projects"][0].update(
            workspaces=[{"repository": "infra-live", "under": str(tmp_path / "everything")}]
        ),
    )
    assert _refused(installation).code is ErrorCode.WORKSPACE_NOT_AUTHORIZED


def test_a_checkout_in_the_state_directory_is_nobody_s_by_its_path_either(
    gateway: Installation, tmp_path: Path
) -> None:
    # Its checkout there, the repository it keeps its commits in elsewhere.
    state = tmp_path / "state"
    linked = state / "runs" / "run_x"
    linked.parent.mkdir(parents=True)
    _git(gateway.repository, "worktree", "add", "-q", "-b", "linked", str(linked))
    gateway.rewrite(
        BINDINGS_FILE,
        lambda bindings: (
            bindings["projects"][0]["workspaces"][0].update(path=str(linked)),
            bindings.update(state_dir=str(state)),
        ),
    )
    assert _refused(gateway, workspace={"cwd": str(linked)}).code is (
        ErrorCode.WORKSPACE_NOT_AUTHORIZED
    )
    # Both there.
    gateway.rewrite(
        BINDINGS_FILE,
        lambda bindings: (
            bindings["projects"][0]["workspaces"][0].update(path=str(gateway.repository)),
            bindings.update(state_dir=str(gateway.repository.parent)),
        ),
    )
    assert _refused(gateway).code is ErrorCode.WORKSPACE_NOT_AUTHORIZED


def test_a_linked_worktree_is_a_workspace_only_with_its_repository_below_the_directory(
    tmp_path: Path,
) -> None:
    installation, tree = _every_repository(tmp_path)
    inside = tree / "src" / "linked"
    _git(installation.repository, "worktree", "add", "-q", "-b", "inside", str(inside))
    run = installation.configuration().pin(
        installation.principal, installation.request(workspace={"cwd": str(inside)})
    )
    assert run.workspace.root == str(inside)
    # A checkout below the directory whose commits would go to a repository outside it.
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    _git(outside, "init", "-q", "-b", "master")
    _commit(outside, {"README.md": "x\n"})
    visiting = tree / "src" / "visiting"
    _git(outside, "worktree", "add", "-q", "-b", "visiting", str(visiting))
    refused = _refused(installation, workspace={"cwd": str(visiting)})
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED


def test_a_checkout_whose_repository_is_kept_in_the_state_directory_is_nobody_s(
    gateway: Installation, tmp_path: Path
) -> None:
    state = tmp_path / "state"
    kept = state / "runs" / "run_x"
    kept.mkdir(parents=True)
    _git(kept, "init", "-q", "-b", "master")
    _commit(kept, _project_files())
    linked = tmp_path / "linked"
    _git(kept, "worktree", "add", "-q", "-b", "linked", str(linked))
    gateway.rewrite(
        BINDINGS_FILE,
        lambda bindings: (
            bindings["projects"][0]["workspaces"][0].update(path=str(linked)),
            bindings.update(state_dir=str(state)),
        ),
    )
    refused = _refused(gateway, workspace={"cwd": str(linked)})
    assert refused.code is ErrorCode.WORKSPACE_NOT_AUTHORIZED


def test_the_hook_finds_the_project_of_a_checkout_named_through_a_link(tmp_path: Path) -> None:
    from agent_router.client.routing import project_of

    checkout = tmp_path / "checkout"
    _write(checkout / PROJECT_FILE, {"project": "infra"})
    (checkout / "src").mkdir()
    shortcuts = tmp_path / "shortcuts"
    _write(shortcuts / PROJECT_FILE, {"project": "payroll"})
    (shortcuts / "infra").symlink_to(checkout / "src")
    assert project_of(str(shortcuts / "infra")) == "infra"


@pytest.mark.parametrize(
    "name",
    [
        "workspace-with-a-path-and-an-under.json",
        "workspace-without-a-place.json",
        "workspace-under-the-root.json",
        "operator-project-with-another-workspace.json",
    ],
)
def test_a_workspace_binding_the_router_refuses_fails_the_schema_too(name: str) -> None:
    from jsonschema import Draft202012Validator

    from agent_router.contracts import harness

    [fixture] = [
        one
        for one in harness.fixtures(ROOT)
        if one.contract == "LocalBindings" and one.id.endswith(name)
    ]
    schema = harness.json_schemas()["LocalBindings"]
    document = json.loads(json.dumps(fixture.document, default=str))
    assert not Draft202012Validator(schema).is_valid(document)


def _on_disk(installation: Installation) -> Configuration:
    """A configuration whose version log is the one on disk, as a supervisor's is."""
    log = FileVersionLog(installation.state / VERSION_LOG_FILE)
    return Configuration(ConfigStore(installation.directory, log))


def test_every_pair_that_was_read_is_read_back_after_a_restart(tmp_path: Path) -> None:
    """Both documents within their own limit; the two together over it, as a pair is kept."""
    installation, tree = _every_repository(tmp_path)
    padding = "#" + "x" * 1000 + "\n"
    for name, size in ((PROJECT_FILE, 1_000_000), (POLICY_FILE, 300_000)):
        text = (tree / name).read_text()
        _write(tree / name, text + padding * (size // len(padding)))
    assert (tree / PROJECT_FILE).stat().st_size + (tree / POLICY_FILE).stat().st_size > MAX_BYTES
    request = installation.request()
    run = _accepted(_on_disk(installation), installation.principal, request)
    restored = _on_disk(installation).restore(_identity_of(run, request), run.repository)
    assert restored.definition == run.definition and restored.versions == run.versions


def test_a_pair_already_kept_is_not_written_again_and_a_short_write_is_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installation, _ = _every_repository(tmp_path)
    request = installation.request()
    first = _accepted(_on_disk(installation), installation.principal, request)
    [kept] = (installation.state / "project-documents").glob("*.pair")
    whole = kept.read_bytes()
    inode = kept.stat().st_ino
    written = os.write

    def half(handle: int, data: Any) -> int:
        # Only the writes of a kept pair take part of what they are given.
        if "project-documents" in os.readlink(f"/proc/self/fd/{handle}"):
            data = bytes(data)[: max(1, len(data) // 2)]
        return written(handle, data)

    monkeypatch.setattr(git_reader.os, "write", half)
    second = _accepted(_on_disk(installation), installation.principal, request)
    # Still what its digests say: kept as it was, not written again.
    assert kept.stat().st_ino == inode and kept.read_bytes() == whole
    kept.unlink()
    third = _accepted(_on_disk(installation), installation.principal, request)
    assert kept.read_bytes() == whole
    monkeypatch.undo()
    for number, run in enumerate((first, second, third)):
        assert _on_disk(installation).restore(
            _identity_of(run, request, number), run.repository
        ).definition == (run.definition)


def test_a_pair_left_by_a_write_whose_flush_failed_is_taken_only_once_it_is_flushed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installation, _ = _every_repository(tmp_path)
    request = installation.request()
    synced = os.fsync
    flushed: list[str] = []

    def failing(handle: int) -> None:
        where = os.readlink(f"/proc/self/fd/{handle}")
        if where.endswith("/project-documents"):
            flushed.append(where)
            raise OSError(5, "Input/output error")
        synced(handle)

    monkeypatch.setattr(git_reader.os, "fsync", failing)
    for attempt in (1, 2):
        with pytest.raises(Refused) as refused:
            _accepted(_on_disk(installation), installation.principal, request)
        assert "could not be written" in " ".join(str(one) for one in refused.value.problems)
        # The copy is there to be seen, and what its digests say; its name was never flushed.
        assert len(list((installation.state / "project-documents").glob("*.pair"))) == 1
        assert len(flushed) == attempt
    monkeypatch.undo()
    run = _accepted(_on_disk(installation), installation.principal, request)
    assert _on_disk(installation).restore(
        _identity_of(run, request), run.repository
    ).definition == (run.definition)


def test_a_temporary_name_that_is_taken_is_left_to_whoever_took_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installation, _ = _every_repository(tmp_path)
    request = installation.request()
    _accepted(_on_disk(installation), installation.principal, request)
    [kept] = (installation.state / "project-documents").glob("*.pair")
    whole = kept.read_bytes()
    kept.unlink()
    taken = kept.parent / f".{kept.name}.00000000"
    taken.write_bytes(b"somebody else's\n")
    nonces = iter(["00000000", "11111111"])
    monkeypatch.setattr(git_reader, "_nonce", lambda: next(nonces))
    run = _accepted(_on_disk(installation), installation.principal, request)
    assert taken.read_bytes() == b"somebody else's\n" and kept.read_bytes() == whole
    assert not (kept.parent / f".{kept.name}.11111111").exists()
    assert _on_disk(installation).restore(_identity_of(run, request), run.repository)


def test_a_kept_directory_that_cannot_be_made_is_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installation, _ = _every_repository(tmp_path)
    made = os.mkdir

    def refused_there(path: Any, *more: Any, **named: Any) -> None:
        if path == "project-documents":
            raise PermissionError(13, "Permission denied")
        made(path, *more, **named)

    monkeypatch.setattr(git_reader.os, "mkdir", refused_there)
    refused = _refused(installation)
    assert refused.code is ErrorCode.INVALID_CONFIGURATION
    assert "project-documents: (directory): could not be made" in " ".join(
        str(one) for one in refused.problems
    )


def test_half_a_release_is_no_release(tmp_path: Path) -> None:
    """A release names one version in both documents; going back to one is a release too."""
    installation, tree = _every_repository(tmp_path)
    configuration = _on_disk(installation)
    one = configuration.pin(installation.principal, installation.request())
    accepted = {name: (tree / name).read_bytes() for name in (PROJECT_FILE, POLICY_FILE)}
    # The operator wrote the new project document and has not written the policy yet.
    _write(tree / PROJECT_FILE, {**_fixture("ProjectConfig", "infra.yaml"), "version": "2"})
    refused = _refused(installation)
    assert refused.code is ErrorCode.INVALID_CONFIGURATION
    assert "a release names one version in both" in " ".join(str(p) for p in refused.problems)
    _versioned(tree, "2")
    two = configuration.pin(installation.principal, installation.request())
    assert (two.versions.project_config, two.versions.project_policy) == ("2", "2")
    for name, data in accepted.items():
        (tree / name).write_bytes(data)
    again = configuration.pin(installation.principal, installation.request())
    assert again.versions == one.versions and again.definition == one.definition


def test_a_state_directory_that_cannot_be_resolved_is_not_its_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.config import resolve

    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    # Missing names at the end follow the part that is there, links resolved.
    assert resolve._resolved(str(tmp_path / "link" / "state" / "x")) == str(real / "state" / "x")
    resolved = os.path.realpath

    def unsearchable(path: Any, *more: Any, **named: Any) -> str:
        if str(path).startswith(str(real)):
            raise PermissionError(13, "Permission denied")
        return resolved(path, *more, **named)

    monkeypatch.setattr(resolve.os.path, "realpath", unsearchable)
    assert resolve._resolved(str(real / "state")) is None


def test_a_link_to_a_directory_not_made_yet_leaves_the_state_directory_unknown(
    tmp_path: Path,
) -> None:
    """Where the link leads would change the moment its target is made."""
    from agent_router.config import resolve

    (tmp_path / "alias").symlink_to(tmp_path / "future")
    assert resolve._resolved(str(tmp_path / "alias" / "state")) is None
    assert resolve._resolved(str(tmp_path / "missing" / "state")) == str(
        tmp_path / "missing" / "state"
    )
    (tmp_path / "future").mkdir()
    assert resolve._resolved(str(tmp_path / "alias" / "state")) == str(
        tmp_path / "future" / "state"
    )


def test_a_git_directory_whose_name_ends_in_a_space_is_one_directory_to_both(
    tmp_path: Path,
) -> None:
    from agent_router.ledger.workspaces import common_dir

    installation, tree = _every_repository(tmp_path)
    checkout = tree / "src" / "spaced"
    checkout.mkdir()
    _git(checkout, "init", "-q", "-b", "master", "--separate-git-dir", str(tree / "meta "))
    _commit(checkout, {"README.md": "x\n"})
    run = installation.configuration().pin(
        installation.principal, installation.request(workspace={"cwd": str(checkout)})
    )
    assert run.repository is not None and run.repository.path == str(tree / "meta ")
    assert common_dir(checkout) == Path(run.repository.path)


def test_git_s_answer_is_a_path_only_when_it_is_one_that_is_there(tmp_path: Path) -> None:
    spaced = tmp_path / "meta "
    spaced.mkdir()
    (tmp_path / "link").symlink_to(spaced)
    assert git_reader.git_path(f"{tmp_path / 'link'}\n".encode()) == str(spaced)
    for answer in (b"", b"relative\n", f"{tmp_path / 'gone'}\n".encode(), b"/a\nb\n"):
        assert git_reader.git_path(answer) is None


def test_a_run_s_commits_go_where_they_went_when_it_was_bound(gateway: Installation) -> None:
    """A checkout still bound by its path, whose repository was moved elsewhere since."""
    configuration = Configuration(gateway.store())
    run = configuration.pin(gateway.principal, gateway.request())
    assert configuration.refresh(run) is not None
    moved = gateway.repository.parent / "moved-git"
    (gateway.repository / ".git").rename(moved)
    (gateway.repository / ".git").write_text(f"gitdir: {moved}\n")
    assert configuration.refresh(run) is None


def test_a_run_s_terms_name_the_tools_each_child_profile_is_given(tmp_path: Path) -> None:
    """What a dispatch is handed for the run's tools counts in its size (ADR 0029). The run's
    terms say which tools each child profile is given: those the rules leave it a read of, on
    a source bound through the router for the profile, and none above the project's
    ceiling."""
    own = _install(tmp_path / "own", "laptop-own-sources.yaml", "alice")
    own.rewrite(
        TRUSTED_POLICY_FILE,
        lambda trusted: trusted.update(_fixture("TrustedPolicy", "acme-every-source.yaml")),
    )

    def given() -> dict[str, tuple[str, ...]]:
        run = _accepted(own.configuration(), own.principal, own.request())
        return dict(run.terms.tools)

    reads = (
        "Atlassian__getJiraIssue",
        "Atlassian__searchJiraIssuesUsingJql",
        "openviking__find",
        "openviking__read",
        "openviking__search",
    )
    # The router's own profile is no child's: its reads are the context's (ADR 0028).
    assert given() == {"planner": reads, "reviewer": reads, "worker": reads}

    # A profile no source is bound through the router for is given none.
    def only_reviewers(bindings: dict[str, Any]) -> None:
        for endpoint in bindings["endpoints"]:
            endpoint["profiles"] = ["router", "reviewer"]

    own.rewrite(BINDINGS_FILE, only_reviewers)
    assert given() == {"reviewer": reads}

    # One bound for it directly is handed to its client, not counted as the run's tools.
    def direct_for_workers(bindings: dict[str, Any]) -> None:
        bindings.pop("context", None)
        gateway, _ = bindings["endpoints"]
        gateway.update(profiles=["worker"], through_router=False)

    own.rewrite(BINDINGS_FILE, direct_for_workers)
    assert given() == {"reviewer": reads}

    # Sources that hold more than the project may read are given to nobody.
    def held_higher(trusted: dict[str, Any]) -> None:
        for grant in trusted["grants"]:
            grant["source_sensitivity"] = "restricted"

    own.rewrite(TRUSTED_POLICY_FILE, held_higher)
    assert given() == {}
