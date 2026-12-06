"""Trusted validation (ADR 0020): the plan reader, the runner, CI evidence and host settings.

Every case here ends closed: what is not known to have passed is no pass,
what a plan does not say it keeps is destroyed, a job that is not exactly the
run's is no evidence, and a host setting nobody reported does not hold.
"""

from __future__ import annotations

import json
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import terraform_plans
from pydantic import ValidationError

from agent_router.contracts.ci import HostSettings, host_blockers
from agent_router.contracts.evidence import ArtifactRef, RevisionSubject
from agent_router.contracts.project import CheckDef, ProjectConfig
from agent_router.contracts.result import run_branch
from agent_router.ledger.artifacts import Artifacts, digest
from agent_router.runtime.sandbox import Sandbox
from agent_router.validation import terraform
from agent_router.validation.ci import CiJob, ci_evidence
from agent_router.validation.runner import PRODUCER, Runner, evidence_id

RUN = f"run_{1:032x}"
BASE, HEAD = "a" * 40, "b" * 40
SUBJECT = RevisionSubject(base_revision=BASE, head_revision=HEAD, diff_digest=digest(b"diff"))
NOW = datetime(2026, 12, 6, 9, 0, tzinfo=UTC)


_real, _plan = terraform_plans.real, terraform_plans.plan


def _without(key: str) -> bytes:
    """Terraform's own plan without a field it writes into every plan."""
    document = json.loads(_plan(["create"]))
    del document[key]
    return json.dumps(document).encode()


# --- reading a plan --------------------------------------------------------------------------


def test_a_plan_is_counted_by_what_its_changes_remove() -> None:
    counted = terraform.count(
        _plan(["no-op"], ["create"], ["update"], ["read"], ["delete"], ["delete", "create"])
    )
    assert (counted.destructive, counted.replacements) == (2, 1)
    # Create-before-destroy is a replacement too, and so is a new one made for one forgotten.
    assert terraform.count(_plan(["create", "delete"])) == terraform.Counted(1, 1)
    assert terraform.count(_plan(["create", "forget"])) == terraform.Counted(1, 1)
    # A plan without changes may say so by leaving the list out.
    nothing = json.loads(_plan())
    del nothing["resource_changes"]
    assert terraform.count(json.dumps(nothing).encode()) == terraform.Counted(0, 0)


@pytest.mark.parametrize(
    ("name", "destructive", "replacements"),
    [
        ("plan-create.json", 0, 0),
        ("plan-no-change.json", 0, 0),
        ("plan-replace.json", 1, 1),
        ("plan-destroy.json", 1, 0),
        ("plan-sensitive-output.json", 0, 0),
    ],
)
def test_terraform_s_own_plans_are_counted(name: str, destructive: int, replacements: int) -> None:
    counted = terraform.count(_real(name))
    assert (counted.destructive, counted.replacements, counted.actions) == (
        destructive,
        replacements,
        0,
    )
    assert counted.sensitive == (name == "plan-sensitive-output.json")


@pytest.mark.parametrize("name", ["state-empty.json", "state-applied.json"])
def test_what_terraform_shows_of_a_state_is_no_plan(name: str) -> None:
    """The same command without a plan file shows the state: nothing it says is a change."""
    with pytest.raises(terraform.Unreadable, match="no plan"):
        terraform.count(_real(name))


def test_a_provider_action_the_plan_invokes_goes_to_a_person() -> None:
    invoked = [{"address": "action.aws_lambda_invoke.notify", "type": "aws_lambda_invoke"}]
    counted = terraform.count(_plan(["no-op"], action_invocations=invoked))
    assert (counted.destructive, counted.replacements, counted.actions) == (1, 0, 1)


@pytest.mark.parametrize(
    "marked",
    [
        {"output_changes": {"label": {"actions": ["create"], "after_sensitive": True}}},
        {
            "resource_changes": [
                {
                    "address": "terraform_data.web",
                    "change": {"actions": ["update"], "after_sensitive": {"tags": [False, True]}},
                }
            ]
        },
        {
            "planned_values": {
                "root_module": {
                    "resources": [
                        {"address": "terraform_data.web", "sensitive_values": {"x": True}}
                    ]
                }
            }
        },
        {"prior_state": {"values": {"outputs": {"label": {"sensitive": True, "value": "x"}}}}},
        {"configuration": {"root_module": {"variables": {"label": {"sensitive": True}}}}},
        {
            "action_invocations": [
                {
                    "address": "action.aws_lambda_invoke.notify",
                    "type": "aws_lambda_invoke",
                    "config_values": {"payload": "x"},
                    "config_sensitive": {"payload": True},
                }
            ]
        },
    ],
    ids=["output", "nested-attribute", "planned-value", "prior-state", "variable", "action"],
)
def test_a_value_marked_sensitive_anywhere_marks_the_plan(marked: dict[str, Any]) -> None:
    assert terraform.count(_plan(["update"], **marked)).sensitive
    unmarked = {"output_changes": {"label": {"actions": ["create"], "after_sensitive": False}}}
    assert not terraform.count(_plan(["update"], **unmarked)).sensitive


@pytest.mark.parametrize(
    "actions",
    [
        ["forget"],
        ["delete", "forget"],
        ["archive"],
        ["update", "move"],
        # Known actions in a sequence Terraform does not write keep nothing either.
        ["update", "no-op"],
        ["read", "create"],
        ["create", "create"],
    ],
)
def test_an_action_not_known_to_keep_a_resource_is_destructive(actions: list[str]) -> None:
    counted = terraform.count(_plan(actions))
    assert (counted.destructive, counted.replacements) == (1, 0)


@pytest.mark.parametrize(
    "plan",
    [
        b"not json",
        b"\xff\xfe",
        b"[]",
        json.dumps({"resource_changes": []}).encode(),
        _plan(["create"], format_version="2.0"),
        _plan(["create"], format_version=1.2),
        _plan(["create"], format_version="any"),
        _plan(["create"], planned_values=None),
        _plan(["create"], errored=True),
        _plan(["create"], errored="false"),
        _plan(["create"], complete=False),
        _plan(["create"], applyable="yes"),
        _plan(["create"], deferred_changes=[{"reason": "provider_config_unknown"}]),
        _plan(["create"], deferred_action_invocations=[{"reason": "deferred_prereq"}]),
        _plan(["create"], action_invocations=["action.x"]),
        _plan(["create"], output_changes=[]),
        _plan(resource_changes={}),
        _plan(resource_changes=[{"change": {}}]),
        _plan(resource_changes=[{"change": None}]),
        _plan(resource_changes=["terraform_data.web"]),
        _plan(resource_changes=[{"change": {"actions": []}}]),
        b'{"format_version": "1.2", "planned_values": {}, "planned_values": {}}',
        _plan(["create"], extra=float("nan")),
        _plan(["create"], extra=float("-inf")),
        _plan(["create"], terraform_version=None),
        _plan(["create"], configuration=1),
        _plan(["create"], planned_values={}),
        _plan(["create"], output_changes={"label": None}),
        _plan(["create"], output_changes={"label": {"after": "x"}}),
        _plan(["create"], resource_drift=[{"address": "terraform_data.web"}]),
        _plan(resource_changes=[{"change": {"actions": ["create"]}}]),
        json.dumps({"format_version": "1.2", "planned_values": {"root_module": {}}}).encode(),
        _without("errored"),
        _without("complete"),
        _without("applyable"),
        _plan(["create"], configuration={"root_module": None}),
        _plan(["create"], planned_values={"root_module": {"resources": True}}),
        _plan(["create"], planned_values={"root_module": {"resources": [{"values": {}}]}}),
        _plan(["create"], planned_values={"root_module": {"child_modules": [None]}}),
        _plan(["create"], prior_state={"format_version": "1.0"}),
        _plan(["create"], prior_state={"values": {"root_module": {"resources": {}}}}),
    ],
    ids=[
        "not-json",
        "not-text",
        "not-an-object",
        "no-format",
        "another-major-format",
        "format-not-text",
        "format-not-a-version",
        "no-planned-values",
        "errored",
        "errored-not-a-flag",
        "incomplete",
        "applyable-not-a-flag",
        "deferred",
        "deferred-action",
        "action-not-an-object",
        "output-changes-not-an-object",
        "changes-not-a-list",
        "no-actions",
        "null-change",
        "change-not-an-object",
        "empty-actions",
        "a-key-twice",
        "nan",
        "infinity",
        "no-terraform-version",
        "configuration-not-an-object",
        "no-root-module",
        "null-output-change",
        "output-change-without-actions",
        "drift-without-a-change",
        "change-of-no-resource",
        "two-fields",
        "no-errored",
        "no-complete",
        "no-applyable",
        "null-configuration-root",
        "resources-not-a-list",
        "resource-without-address",
        "child-module-not-an-object",
        "prior-state-without-values",
        "prior-state-resources-not-a-list",
    ],
)
def test_what_is_not_a_whole_plan_is_counted_as_nothing(plan: bytes) -> None:
    with pytest.raises(terraform.Unreadable):
        terraform.count(plan)


# --- the runner --------------------------------------------------------------------------------


def _program(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _check(argv: list[str], kind: str = "lint", **more: Any) -> CheckDef:
    return CheckDef.parse(
        {"id": "lint", "kind": kind, "argv": argv, "definition": [".lint.cfg"], **more}
    )


def _runner(tmp: Path, sandbox: Sandbox | None = None) -> tuple[Runner, Artifacts]:
    state = tmp / "state"
    state.mkdir(exist_ok=True, mode=0o700)
    artifacts = Artifacts(state)
    clock = iter(NOW + timedelta(seconds=second) for second in range(1000))
    return (
        Runner(
            artifacts,
            sandbox=sandbox,
            clock=lambda: next(clock),
            retention=lambda now: now + timedelta(days=30),
        ),
        artifacts,
    )


def _ran(tmp: Path, check: CheckDef, sandbox: Sandbox | None = None) -> Any:
    files = tmp / "files"
    files.mkdir(exist_ok=True)
    runner, _ = _runner(tmp, sandbox)
    return runner.run(check, run_id=RUN, subject=SUBJECT, files=files, private=tmp / "private")


def test_a_check_that_exits_with_0_passed_and_its_evidence_is_the_routers(tmp_path: Path) -> None:
    program = _program(tmp_path / "bin", "lint", "echo clean\n")
    ran = _ran(tmp_path, _check([str(program)]))
    evidence = ran.evidence
    assert (evidence.status, ran.why) == ("passed", None)
    assert evidence.producer.kind == "trusted_runner" and evidence.producer.id == PRODUCER
    assert evidence.subject == SUBJECT and evidence.run_id == RUN
    assert evidence.evidence_id == evidence_id(RUN, "lint", SUBJECT)
    [log] = evidence.artifacts
    assert log.kind == "log" and (log.base_revision, log.head_revision) == (BASE, HEAD)


def test_a_check_that_exits_otherwise_failed(tmp_path: Path) -> None:
    program = _program(tmp_path / "bin", "lint", "echo 'main.tf is not formatted' >&2\nexit 3\n")
    ran = _ran(tmp_path, _check([str(program)]))
    assert ran.evidence.status == "failed" and "status 3" in (ran.why or "")


@pytest.mark.parametrize(
    ("argv", "why"),
    [
        (["no-such-program-anywhere"], "is not there"),
        (["/nonexistent/lint"], "is not there"),
    ],
)
def test_a_check_that_cannot_start_is_an_error_not_a_pass(
    tmp_path: Path, argv: list[str], why: str
) -> None:
    _program(tmp_path, "outside.sh", "exit 0\n")
    ran = _ran(tmp_path, _check(argv))
    assert ran.evidence.status == "error" and why in (ran.why or ""), ran.why


def test_a_check_that_runs_out_of_time_is_an_error(tmp_path: Path) -> None:
    program = _program(tmp_path / "bin", "slow", "sleep 30\n")
    ran = _ran(tmp_path, _check([str(program)], timeout_s=1))
    assert ran.evidence.status == "error" and "timeout" in (ran.why or "")


def test_a_program_of_the_revision_is_named_from_its_root(tmp_path: Path) -> None:
    _program(tmp_path / "files" / "scripts", "lint.sh", "exit 0\n")
    ran = _ran(tmp_path, _check(["scripts/lint.sh"], definition=["scripts/**"]))
    assert ran.evidence.status == "passed", ran.why


def test_a_program_of_the_revision_is_part_of_the_check_s_definition() -> None:
    assert _check(["./scripts/lint.sh"], definition=["scripts/lint.sh"])
    for argv, definition in (
        (["scripts/lint.sh"], []),
        (["scripts/lint.sh"], ["docs/**"]),
        (["scripts/../../lint.sh"], ["**"]),
    ):
        with pytest.raises(ValidationError, match="definition"):
            _check(argv, definition=definition)


def test_a_program_of_the_revision_reached_through_a_link_is_not_run(tmp_path: Path) -> None:
    # The definition names the link; the change could rewrite the file it leads to.
    _program(tmp_path / "files" / "tools", "real.sh", "exit 0\n")
    (tmp_path / "files" / "scripts").mkdir(parents=True)
    (tmp_path / "files" / "scripts" / "lint.sh").symlink_to("../tools/real.sh")
    (tmp_path / "files" / "scripts" / "away.sh").symlink_to(tmp_path / "outside.sh")
    _program(tmp_path, "outside.sh", "exit 0\n")
    for name in ("lint.sh", "away.sh"):
        ran = _ran(tmp_path, _check([f"scripts/{name}"], definition=["scripts/**"]))
        assert ran.evidence.status == "error" and "is not there" in (ran.why or "")


def test_a_check_sees_no_secret_and_has_a_home_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-the-routers-own")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    program = _program(
        tmp_path / "bin",
        "env",
        'env | sort\n[ "$HOME" = "$PWD" ] && exit 9\ntouch "$HOME/x" "$TMPDIR/y" || exit 8\n',
    )
    ran = _ran(tmp_path, _check([str(program)]))
    assert ran.evidence.status == "passed", ran.why
    runner, artifacts = _runner(tmp_path)
    [log] = ran.evidence.artifacts
    said = artifacts.read(log.digest).decode()
    assert "sk-ant" not in said and "ANTHROPIC" not in said and "proxy.example" not in said
    assert f"HOME={tmp_path / 'private' / 'home'}" in said


def test_a_log_is_kept_without_what_looks_like_a_credential(tmp_path: Path) -> None:
    program = _program(
        tmp_path / "bin", "leak", "echo 'token = glpat-abcdefghijklmnopqrst'\nexit 1\n"
    )
    ran = _ran(tmp_path, _check([str(program)]))
    _, artifacts = _runner(tmp_path)
    [log] = ran.evidence.artifacts
    assert "glpat-abcdefghijklmnopqrst" not in artifacts.read(log.digest).decode()


def test_a_plan_check_binds_its_evidence_to_the_plan_the_router_counted(tmp_path: Path) -> None:
    plan = _plan(["delete", "create"], ["update"])
    (tmp_path / "plan.json").write_bytes(plan)
    program = _program(tmp_path / "bin", "plan", f"cat '{tmp_path / 'plan.json'}'\n")
    ran = _ran(tmp_path, _check([str(program)], kind="terraform_plan"))
    evidence = ran.evidence
    assert evidence.status == "passed", ran.why
    assert (evidence.destructive_changes, evidence.replacements) == (1, 1)
    [kept] = [one for one in evidence.artifacts if one.kind == "iac_plan"]
    _, artifacts = _runner(tmp_path)
    assert evidence.plan_digest == kept.digest
    assert json.loads(artifacts.read(kept.digest)) == json.loads(plan)


@pytest.mark.parametrize(
    ("body", "status"),
    [("echo 'Error: no state'\nexit 1\n", "failed"), ("echo 'Plan: 1 to add'\n", "error")],
    ids=["plan-failed", "summary-not-a-plan"],
)
def test_a_plan_check_without_a_plan_reports_none(tmp_path: Path, body: str, status: str) -> None:
    program = _program(tmp_path / "bin", "plan", body)
    evidence = _ran(tmp_path, _check([str(program)], kind="terraform_plan")).evidence
    assert evidence.status == status
    assert (evidence.plan_digest, evidence.destructive_changes, evidence.replacements) == (
        None,
        None,
        None,
    )
    assert not [one for one in evidence.artifacts if one.kind == "iac_plan"]


def test_a_ci_job_is_not_run_by_the_router(tmp_path: Path) -> None:
    check = CheckDef.parse(
        {"id": "plan", "kind": "terraform_plan", "ci_job": "plan", "ci_definition": [".ci.yml"]}
    )
    with pytest.raises(ValueError, match="not run by the router"):
        _ran(tmp_path, check)


def _usable(tmp: Path) -> str | None:
    return Sandbox().ready(tmp / "probe")


def test_a_check_runs_in_the_sandbox_without_network(tmp_path: Path) -> None:
    why = _usable(tmp_path)
    if why is not None:
        pytest.skip(f"no sandbox here: {why}")
    outside = tmp_path / "outside.txt"
    outside.write_text("the person's file\n")
    program = _program(
        tmp_path / "bin",
        "probe",
        f"cat '{outside}' && exit 7\n"
        # A network of its own with nothing but the loopback in it.
        "[ \"$(tail -n +3 /proc/net/dev | grep -vc '^ *lo:')\" = 0 ] || exit 6\n"
        "touch ./made-by-the-check || exit 5\n"
        "exit 0\n",
    )
    ran = _ran(tmp_path, _check([str(program)]), Sandbox())
    assert ran.evidence.status == "passed", ran.why


# --- CI ---------------------------------------------------------------------------------------

PLAN_JOB = CheckDef.parse(
    {
        "id": "terraform-plan",
        "kind": "terraform_plan",
        "ci_job": "plan:staging",
        "ci_definition": [".gitlab-ci.yml"],
    }
)


def _job(**changes: Any) -> CiJob:
    fields: dict[str, Any] = {
        "name": "plan:staging",
        "status": "success",
        "sha": HEAD,
        "ref": run_branch(RUN),
        "url": "https://gitlab.example.com/acme/infra-live/-/jobs/42",
        "pipeline_id": "17",
        "started_at": NOW,
        "finished_at": NOW + timedelta(minutes=3),
        "plan": _plan(["update"]),
    }
    return CiJob(**{**fields, **changes})


def _kept(content: bytes) -> ArtifactRef:
    return ArtifactRef(
        artifact_id=f"art_{digest(content)[7:39]}",
        run_id=RUN,
        kind="iac_plan",
        digest=digest(content),
        size_bytes=len(content),
        media_type="application/json",
        base_revision=BASE,
        head_revision=HEAD,
        created_at=NOW,
    )


def _from_ci(found: Any, check: CheckDef = PLAN_JOB) -> Any:
    return ci_evidence(check, found, run_id=RUN, subject=SUBJECT, keep=_kept)


def test_a_plan_job_of_the_run_s_head_and_branch_is_evidence_counted_by_the_router() -> None:
    evidence = _from_ci(_job(plan=_plan(["delete"], ["create"])))
    assert evidence is not None and evidence.status == "passed"
    assert evidence.producer.kind == "external_ci" and evidence.producer.job == "plan:staging"
    assert (evidence.destructive_changes, evidence.replacements) == (1, 0)
    assert evidence.plan_digest == digest(_plan(["delete"], ["create"]))


@pytest.mark.parametrize(("status", "expected"), [("failed", "failed"), ("canceled", "error")])
def test_a_job_that_did_not_succeed_is_no_pass(status: str, expected: str) -> None:
    evidence = _from_ci(_job(status=status, plan=None))
    assert evidence is not None and evidence.status == expected
    assert evidence.plan_digest is None and evidence.destructive_changes is None


@pytest.mark.parametrize(
    "found",
    [
        None,
        "unknown",
        _job(status="running"),
        _job(status="pending"),
        _job(status="manual"),
        _job(status="skipped"),
        _job(sha="c" * 40),
        _job(ref="master"),
        _job(name="plan:production"),
        _job(url="http://gitlab.example.com/jobs/42"),
        _job(url="https://user@gitlab.example.com/jobs/42"),
        _job(finished_at=NOW - timedelta(minutes=1)),
    ],
    ids=[
        "no-job",
        "not-known",
        "running",
        "pending",
        "manual",
        "skipped",
        "another-commit",
        "another-branch",
        "another-job",
        "plain-http",
        "credentials-in-the-link",
        "ends-before-it-starts",
    ],
)
def test_a_job_that_is_not_exactly_the_run_s_is_no_evidence(found: Any) -> None:
    assert _from_ci(found) is None


@pytest.mark.parametrize("plan", [None, b"Plan: 1 to add, 0 to change, 0 to destroy."])
def test_a_plan_job_that_succeeded_without_a_countable_plan_is_an_error(
    plan: bytes | None,
) -> None:
    evidence = _from_ci(_job(plan=plan))
    assert evidence is not None and evidence.status == "error"
    assert evidence.destructive_changes is None


def test_a_plan_that_cannot_be_kept_is_an_error() -> None:
    evidence = ci_evidence(PLAN_JOB, _job(), run_id=RUN, subject=SUBJECT, keep=lambda _: None)
    assert evidence is not None and evidence.status == "error"


def test_a_local_check_is_not_read_from_ci() -> None:
    with pytest.raises(ValueError, match="not read from CI"):
        _from_ci(_job(), _check(["lint"]))


# --- host settings ----------------------------------------------------------------------------

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "v1" / "valid"


def _project() -> ProjectConfig:
    import yaml

    return ProjectConfig.parse(
        yaml.safe_load((FIXTURES / "ProjectConfig" / "infra.yaml").read_text())
    )


def _settings(**changes: Any) -> HostSettings:
    import yaml

    document = yaml.safe_load((FIXTURES / "HostSettings" / "gitlab-protected.yaml").read_text())
    return HostSettings.parse({**document, **changes})


def test_a_host_that_enforces_everything_blocks_nothing() -> None:
    assert host_blockers(_project(), _settings()) == ()


@pytest.mark.parametrize(
    ("changes", "words"),
    [
        ({"default_branch_protected": False}, "protected"),
        ({"pipeline_must_succeed": None}, "pipeline that succeeded"),
        ({"approvals_required": 0}, "person's approval"),
        ({"author_may_approve": True}, "author"),
        ({"approvals_reset_on_push": None}, "taken back"),
        ({"code_owner_paths": None}, "code owners"),
        ({"code_owner_paths": ["ci/**", ".gitlab-ci.yml"]}, ".agent-router/**"),
        ({"code_owner_paths": [".agent-router/**", ".gitlab-ci.yml"]}, "ci/**"),
        ({"run_branch_secrets": True}, "protected secrets"),
        ({"deployment_approval_required": False}, "deployment"),
        ({"router_may_deploy": None}, "router's identity"),
    ],
)
def test_a_host_setting_that_does_not_hold_or_is_not_known_blocks(
    changes: dict[str, Any], words: str
) -> None:
    found = host_blockers(_project(), _settings(**changes))
    assert [one.code for one in found] == ["policy_denied"], found
    assert words in found[0].message


def test_a_host_that_reported_nothing_blocks_on_everything() -> None:
    found = host_blockers(_project(), HostSettings(contract_version="1"))
    assert len(found) == 9


def test_a_code_owner_of_everything_owns_the_router_s_documents_too() -> None:
    assert host_blockers(_project(), _settings(code_owner_paths=["**"])) == ()


# --- round 1 of TCD-72's review ------------------------------------------------------------------


@pytest.mark.parametrize("newline", [b"", b"\n"])
def test_a_plan_is_counted_kept_and_digested_as_exactly_the_bytes_written(
    tmp_path: Path, newline: bytes
) -> None:
    plan = _plan(["update"]) + newline
    (tmp_path / "plan.json").write_bytes(plan)
    program = _program(tmp_path / "bin", "plan", f"cat '{tmp_path / 'plan.json'}'\n")
    evidence = _ran(tmp_path, _check([str(program)], kind="terraform_plan")).evidence
    assert evidence.status == "passed"
    assert evidence.plan_digest == digest(plan)
    [kept] = [one for one in evidence.artifacts if one.kind == "iac_plan"]
    _, artifacts = _runner(tmp_path)
    assert artifacts.read(kept.digest) == plan and kept.size_bytes == len(plan)
    # The same bytes from CI are the same plan, by the same digest.
    from_ci = _from_ci(_job(plan=plan))
    assert from_ci is not None and from_ci.plan_digest == evidence.plan_digest


class _Unkept(Artifacts):
    """A store that cannot keep anything: the disk is full."""

    def keep(self, content: bytes) -> str:
        raise OSError(28, "No space left on device")


def test_output_that_cannot_be_kept_is_an_error_not_silence(tmp_path: Path) -> None:
    program = _program(tmp_path / "bin", "lint", "echo clean\n")
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    clock = iter(NOW + timedelta(seconds=second) for second in range(1000))
    runner = Runner(_Unkept(state), sandbox=None, clock=lambda: next(clock))
    files = tmp_path / "files"
    files.mkdir()
    ran = runner.run(
        _check([str(program)]), run_id=RUN, subject=SUBJECT, files=files, private=tmp_path / "p"
    )
    assert ran.evidence.status == "error" and "could not be kept" in (ran.why or "")
    # A check that wrote nothing has nothing to keep: it passed.
    quiet = _program(tmp_path / "bin", "quiet", "exit 0\n")
    ran = runner.run(
        _check([str(quiet)]), run_id=RUN, subject=SUBJECT, files=files, private=tmp_path / "q"
    )
    assert (ran.evidence.status, ran.evidence.artifacts) == ("passed", ())


@pytest.mark.parametrize(
    "stale",
    [
        {"digest": digest(b"another plan")},
        {"size_bytes": 1},
        {"run_id": f"run_{2:032x}"},
        {"head_revision": "c" * 40},
        {"kind": "log"},
    ],
    ids=["digest", "size", "run", "revision", "kind"],
)
def test_a_ci_plan_kept_as_anything_but_the_bytes_counted_is_an_error(
    stale: dict[str, Any],
) -> None:
    def keep(content: bytes) -> ArtifactRef:
        return _kept(content).model_copy(update=stale)

    evidence = ci_evidence(PLAN_JOB, _job(), run_id=RUN, subject=SUBJECT, keep=keep)
    assert evidence is not None and evidence.status == "error"
    assert evidence.plan_digest is None and evidence.artifacts == ()


def test_a_program_by_its_whole_path_is_an_installation_of_the_operator_s(
    tmp_path: Path,
) -> None:
    inside = _program(tmp_path / "files" / "bin", "lint", "exit 0\n")
    ran = _ran(tmp_path, _check([str(inside)]))
    assert ran.evidence.status == "error" and "not the operator's" in (ran.why or "")
    shared = _program(tmp_path / "bin", "lint", "exit 0\n")
    shared.chmod(0o775)
    ran = _ran(tmp_path, _check([str(shared)]))
    assert ran.evidence.status == "error"
    shared.chmod(0o755)
    assert _ran(tmp_path, _check([str(shared)])).evidence.status == "passed"
    # A directory somebody else may write to: another program could be put under the name.
    shared.parent.chmod(0o777)
    assert _ran(tmp_path, _check([str(shared)])).evidence.status == "error"
    shared.parent.chmod(0o755)


def test_a_program_is_the_operator_s_along_the_name_the_check_gives(tmp_path: Path) -> None:
    """An installed alias, a link to the program, is followed; every directory the name is
    looked up through must be the operator's too, not only those of the program's file."""
    real = _program(tmp_path / "real", "lint", "exit 0\n")
    alias = tmp_path / "bin" / "lint"
    alias.parent.mkdir()
    alias.symlink_to(real)
    assert _ran(tmp_path, _check([str(alias)])).evidence.status == "passed"
    relative = tmp_path / "rel" / "lint"
    relative.parent.mkdir()
    relative.symlink_to(Path("..") / "real" / "lint")
    assert _ran(tmp_path, _check([str(relative)])).evidence.status == "passed"
    # The directory of the name somebody else may write to: the link could be another.
    alias.parent.chmod(0o777)
    ran = _ran(tmp_path, _check([str(alias)]))
    assert ran.evidence.status == "error" and "not the operator's" in (ran.why or "")
    alias.parent.chmod(0o755)
    # A directory a link leads through, too.
    (tmp_path / "hop").symlink_to(tmp_path / "open")
    (tmp_path / "open").mkdir(mode=0o755)
    _program(tmp_path / "open", "lint", "exit 0\n")
    hop = str(tmp_path / "hop" / "lint")
    assert _ran(tmp_path, _check([hop])).evidence.status == "passed"
    (tmp_path / "open").chmod(0o777)
    assert _ran(tmp_path, _check([hop])).evidence.status == "error"
    (tmp_path / "open").chmod(0o755)


def test_a_file_given_by_its_whole_path_is_the_operator_s_installation(tmp_path: Path) -> None:
    """A script or a configuration a check is given by its whole path is not the revision's:
    one inside the revision's copy, or one somebody else may change, is no input of it."""
    files = tmp_path / "files"
    files.mkdir()
    inside = files / "verify.py"
    inside.write_text("print('ok')\n")
    python = _program(tmp_path / "bin", "python3", "exit 0\n")
    ran = _ran(tmp_path, _check([str(python), str(inside)]))
    assert ran.evidence.status == "error" and "is given is not the operator's" in (ran.why or "")
    style = tmp_path / "etc" / "style.toml"
    style.parent.mkdir()
    style.write_text("line-length = 93\n")
    ruff = _program(tmp_path / "bin", "ruff", "exit 0\n")
    assert _ran(tmp_path, _check([str(ruff), "--config", str(style)])).evidence.status == "passed"
    style.chmod(0o666)
    ran = _ran(tmp_path, _check([str(ruff), "--config", str(style)]))
    assert ran.evidence.status == "error" and "is given is not the operator's" in (ran.why or "")


@pytest.mark.parametrize("ending", ["/", "/.", "/..", "/../lint/"])
def test_a_name_the_system_would_not_resolve_to_a_file_is_no_program(
    tmp_path: Path, ending: str
) -> None:
    """A trailing slash asks for a directory, ``..`` and ``.`` end at one: the walk ends
    where the system's would, and only a regular file there is a program."""
    real = _program(tmp_path / "real", "lint", "exit 0\n")
    ran = _ran(tmp_path, _check([str(real) + ending]))
    assert ran.evidence.status == "error" and "not the operator's" in (ran.why or "")
    # A link whose target asks for a directory, to a file.
    link = tmp_path / "bin" / "lint"
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(str(real) + "/")
    with pytest.raises(NotADirectoryError):
        link.stat()
    ran = _ran(tmp_path, _check([str(link)]))
    assert ran.evidence.status == "error" and "not the operator's" in (ran.why or "")


def test_a_program_on_the_path_is_the_operator_s_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.validation import runner as running

    shared = tmp_path / "shared"
    _program(shared, "lint", "exit 0\n")
    monkeypatch.setattr(running.environment, "PATH", str(shared))
    assert _ran(tmp_path, _check(["lint"])).evidence.status == "passed"
    shared.chmod(0o777)
    ran = _ran(tmp_path, _check(["lint"]))
    assert ran.evidence.status == "error" and "not the operator's" in (ran.why or "")
    shared.chmod(0o755)


def test_a_program_of_another_user_s_is_not_the_operator_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_router.validation import runner as running

    program = _program(tmp_path / "bin", "lint", "exit 0\n")
    owner = program.stat().st_uid
    monkeypatch.setattr(running.os, "geteuid", lambda: owner + 1)
    if owner == 0:
        pytest.skip("root's files are the operator's to every user")
    ran = _ran(tmp_path, _check([str(program)]))
    assert ran.evidence.status == "error" and "not the operator's" in (ran.why or "")


def test_a_local_check_names_what_decides_how_it_judges() -> None:
    with pytest.raises(ValidationError, match="definition"):
        CheckDef.parse({"id": "lint", "kind": "lint", "argv": ["/opt/bin/lint"]})
    with pytest.raises(ValidationError, match="definition"):
        CheckDef.parse({"id": "lint", "kind": "lint", "argv": ["make", "lint"]})
    # A tool the router knows brings what it reads, wherever a patch puts it.
    ruff = CheckDef.parse({"id": "lint", "kind": "lint", "argv": ["ruff", "check", "."]})
    assert ruff.defined_by(["pyproject.toml"]) and ruff.defined_by(["sub/dir/ruff.toml"])
    assert not ruff.defined_by(["src/app.py"])
    tests = CheckDef.parse({"id": "test", "kind": "test", "argv": ["python", "-m", "pytest", "-q"]})
    for path in ("tests/new/conftest.py", "setup.cfg", "lib/sitecustomize.py", "x.pth"):
        assert tests.defined_by([path]), path
    assert not tests.defined_by(["tests/test_app.py"])
    # The operator's own script, outside the repository: Python's own files still count.
    script = CheckDef.parse({"id": "v", "kind": "lint", "argv": ["python3", "/opt/checks/v.py"]})
    assert script.defined_by(["lib/sitecustomize.py"]) and not script.defined_by(["v.py"])


@pytest.mark.parametrize(
    "argv",
    [
        # A word that is a tool's name, but not the program the check runs.
        ["/opt/bin/wrap", "ruff", "check"],
        ["env", "ruff", "check"],
        ["sh", "-c", "ruff check ."],
        # Python running something the router does not follow.
        ["python", "-c", "import app"],
        ["python", "-m", "app.checks"],
        ["python"],
        # A known tool given what it is not known to read, or a file not of the repository.
        ["pytest", "-p", "tests.plugin"],
        ["pytest", "@ci/args.txt"],
        ["pytest", "-p=tests.plugin"],
        ["pytest", "-ptests.plugin"],
        ["pytest", "-c../pytest.ini"],
        ["ruff", "check", "--config", "../style.toml"],
        ["ruff", "check", "--config", "ci/*.toml"],
        ["mypy", "--config-file"],
        ["python", "../verify.py"],
        ["bin/check"],
    ],
)
def test_a_check_in_a_form_the_router_does_not_follow_names_its_definition(
    argv: list[str],
) -> None:
    with pytest.raises(ValidationError, match="definition"):
        CheckDef.parse({"id": "lint", "kind": "lint", "argv": argv})
    named = CheckDef.parse({"id": "lint", "kind": "lint", "argv": argv, "definition": ["**"]})
    assert named.defined_by(["anything"])


@pytest.mark.parametrize(
    ("owners", "covered"),
    [
        (["**"], True),
        (["ci/**", ".agent-router/**", ".gitlab-ci.yml"], True),
        (["ci/**", ".agent-router/**", "*.yml"], True),
        (["ci/deploy/**", "ci/*", ".agent-router/**", ".gitlab-ci.yml"], False),
        (["ci/*", ".agent-router/**", ".gitlab-ci.yml"], False),
        (["ci/*.yml", ".agent-router/**", ".gitlab-ci.yml"], False),
        (["c*/**", ".agent-router/**", ".gitlab-ci.yml"], False),
    ],
    ids=[
        "everything",
        "the-same-globs",
        "a-glob-of-the-file",
        "two-parts-of-the-directory",
        "direct-files-only",
        "some-direct-files",
        "a-glob-directory",
    ],
)
def test_a_code_owner_covers_a_required_path_only_when_it_is_shown_to(
    owners: list[str], covered: bool
) -> None:
    """``ci/**`` names files at any depth: only an owner of all of them covers it."""
    found = host_blockers(_project(), _settings(code_owner_paths=owners))
    assert (found == ()) is covered, found
