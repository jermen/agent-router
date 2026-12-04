from __future__ import annotations

import io
import json
import shutil
import sys
from pathlib import Path

import pytest
import yaml
from conftest import ROOT

from agent_router.cli import main


def test_contracts_check_passes_on_the_repository(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["contracts", "check", "--root", str(ROOT)]) == 0
    assert "0 problem(s)" in capsys.readouterr().out


def test_export_check_detects_drift(tmp_path: Path) -> None:
    shutil.copytree(ROOT / "schemas", tmp_path / "schemas")
    assert main(["contracts", "export", "--check", "--root", str(tmp_path)]) == 0
    schema = tmp_path / "schemas/v1/TaskRequest.schema.json"
    schema.write_text(schema.read_text().replace("idempotency_key", "idempotency"))
    (tmp_path / "schemas/v1/Stray.schema.json").write_text("{}\n")
    assert main(["contracts", "export", "--check", "--root", str(tmp_path)]) == 1
    assert main(["contracts", "export", "--root", str(tmp_path)]) == 0
    assert schema.read_text() == (ROOT / "schemas/v1/TaskRequest.schema.json").read_text()


def test_every_command_takes_its_options_by_their_whole_names(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One grammar for the whole program: what a check reads is what the program takes."""
    assert main(["contracts", "export", "--root", str(tmp_path)]) == 0
    capsys.readouterr()
    for words in (
        ["contracts", "export", "--che", "--root", str(tmp_path)],
        ["contracts", "export", "--check", "--ro", str(tmp_path)],
        ["contracts", "check", "--roo", str(tmp_path)],
        ["mcp", "serve", "--sub"],
        ["mcp", "serve", "--di", str(tmp_path)],
    ):
        with pytest.raises(SystemExit) as stopped:
            main(words)
        assert stopped.value.code == 2, words
        assert "unrecognized arguments" in capsys.readouterr().err, words
    assert main(["contracts", "export", "--check", "--root", str(tmp_path)]) == 0


def test_a_stdio_endpoint_without_a_program_is_a_document_that_is_invalid(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Said as any invalid document is, and not as a failure of the program that reads it."""
    good = ROOT / "fixtures/v1/valid/LocalBindings/laptop-direct-servers.yaml"
    document = yaml.safe_load(good.read_text())
    assert document["endpoints"][3]["transport"] == "stdio"
    document["endpoints"][3]["command"] = []
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(document)))
    assert main(["contracts", "validate", "LocalBindings", "-"]) == 1
    said = capsys.readouterr()
    assert said.err.startswith("invalid LocalBindings: endpoints.3.command: ")
    assert "at least 1 item" in said.err and "Traceback" not in said.err + said.out


def test_validate_reports_a_bad_document(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = ROOT / "fixtures/v1/valid/TaskRequest/plan-jira.json"
    assert main(["contracts", "validate", "TaskRequest", str(good)]) == 0
    bad = tmp_path / "request.json"
    bad.write_text(good.read_text().replace('"mode": "plan"', '"mode": "plan", "approved": true'))
    assert main(["contracts", "validate", "TaskRequest", str(bad)]) == 1
    assert "approved" in capsys.readouterr().err


def test_validate_does_not_echo_rejected_values(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A document is often invalid because it holds a secret; the report must not repeat it."""
    secret = "sk-0123456789abcdef0123456789abcdef"
    registry = ROOT / "fixtures/v1/valid/ModelRegistry/three-manufacturers.yaml"
    bad = tmp_path / "registry.yaml"
    bad.write_text(registry.read_text().replace("vault:kv/agent-router/moonshot#api_key", secret))
    assert main(["contracts", "validate", "ModelRegistry", str(bad)]) == 1
    captured = capsys.readouterr()
    assert "models.3.auth.credential" in captured.err
    assert secret not in captured.err + captured.out


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("broken.json", '{"token": "sk-live-do-not-print",'),
        ("broken.yaml", "key: [sk-live-do-not-print"),
    ],
)
def test_validate_reports_a_malformed_file_without_quoting_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str, text: str
) -> None:
    bad = tmp_path / name
    bad.write_text(text)
    assert main(["contracts", "validate", "TaskRequest", str(bad)]) == 2
    captured = capsys.readouterr()
    assert "not well-formed" in captured.err
    assert "do-not-print" not in captured.err + captured.out


def test_validate_reports_a_missing_file(tmp_path: Path) -> None:
    assert main(["contracts", "validate", "TaskRequest", str(tmp_path / "absent.json")]) == 2


def test_check_fails_on_a_broken_fixture(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("schemas", "fixtures"):
        shutil.copytree(ROOT / name, tmp_path / name)
    target = tmp_path / "fixtures/v1/valid/TaskRequest/plan-jira.json"
    target.write_text(target.read_text().replace('"plan"', '"deploy"'))
    assert main(["contracts", "check", "--root", str(tmp_path)]) == 1
    assert "FAIL valid/TaskRequest/plan-jira.json" in capsys.readouterr().err


def test_check_fails_when_a_journey_stops_agreeing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Documents that are each valid but no longer tell one story fail the check."""
    for name in ("schemas", "fixtures"):
        shutil.copytree(ROOT / name, tmp_path / name)
    registry = tmp_path / "fixtures/v1/valid/ModelRegistry/three-manufacturers.yaml"
    registry.write_text(registry.read_text().replace("gpt-6.2-astra", "gpt-6.3-nova"))
    assert main(["contracts", "check", "--root", str(tmp_path)]) == 1
    assert "FAIL journey execute-accepted" in capsys.readouterr().err


def test_validate_reports_an_impossible_date_as_malformed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The YAML loader raises a plain ValueError for 2026-02-30; that is not a crash."""
    bad = tmp_path / "registry.yaml"
    bad.write_text("contract_version: '1'\nverified_on: 2026-02-30\n")
    assert main(["contracts", "validate", "ModelRegistry", str(bad)]) == 2
    assert "not well-formed" in capsys.readouterr().err
