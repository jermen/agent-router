"""Every fixture behaves as declared, under the models and under the JSON Schemas."""

from __future__ import annotations

import json
from collections import Counter

import pytest
from conftest import ROOT
from jsonschema import Draft202012Validator

from agent_router.contracts import CONTRACTS, TaskRequest, harness

FIXTURES = list(harness.fixtures(ROOT))
SCHEMAS = harness.json_schemas()
EXTRA = "Extra inputs are not permitted"


@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda fixture: fixture.id)
def test_fixture_behaves_as_declared(fixture: harness.Fixture) -> None:
    assert harness.check_fixture(fixture) is None


def test_every_contract_has_valid_and_invalid_examples() -> None:
    valid = Counter(f.contract for f in FIXTURES if f.valid)
    invalid = Counter(f.contract for f in FIXTURES if not f.valid)
    assert set(valid) == set(CONTRACTS)
    # The request/response wrappers of the task interface have no cross-field rules.
    wrappers = {"SubmitResponse", "RunRef", "RunStatus", "CancelRequest", "CancelResponse"}
    assert set(invalid) == set(CONTRACTS) - wrappers - {"RouterError"}


def _wire(document: object) -> object:
    """The document as it travels: YAML dates become strings, as in ``Contract.parse``."""
    return json.loads(json.dumps(document, default=str))


@pytest.mark.parametrize(
    "fixture", [f for f in FIXTURES if f.valid], ids=lambda fixture: fixture.id
)
def test_valid_fixture_passes_the_json_schema(fixture: harness.Fixture) -> None:
    Draft202012Validator(SCHEMAS[fixture.contract]).validate(_wire(fixture.document))


@pytest.mark.parametrize(
    "fixture",
    [f for f in FIXTURES if not f.valid and EXTRA in f.error],
    ids=lambda fixture: fixture.id,
)
def test_smuggled_field_fails_the_json_schema_too(fixture: harness.Fixture) -> None:
    """Consumers that only use the schemas also reject caller-supplied authority."""
    validator = Draft202012Validator(SCHEMAS[fixture.contract])
    assert not validator.is_valid(_wire(fixture.document))


def test_schemas_are_closed() -> None:
    """No object in any schema accepts unknown properties."""

    def objects(node: object) -> list[dict[str, object]]:
        found: list[dict[str, object]] = []
        if isinstance(node, dict):
            if node.get("type") == "object" and "properties" in node:
                found.append(node)
            for value in node.values():
                found += objects(value)
        elif isinstance(node, list):
            for value in node:
                found += objects(value)
        return found

    for name, schema in SCHEMAS.items():
        for definition in objects(schema):
            assert definition.get("additionalProperties") is False, (name, definition.get("title"))


def test_committed_schemas_match_the_models() -> None:
    assert harness.schema_drift(ROOT) == []


def test_request_fingerprint_ignores_key_and_client_labels() -> None:
    document = next(f.document for f in FIXTURES if f.id == "valid/TaskRequest/plan-jira.json")
    original = TaskRequest.parse(document)
    relabelled = TaskRequest.parse(
        {
            **document,
            "idempotency_key": "another-key-0001",
            "client": {"name": "cli", "version": "0.1.0"},
        }
    )
    changed = TaskRequest.parse({**document, "mode": "execute"})
    assert original.fingerprint() == relabelled.fingerprint()
    assert original.fingerprint() != changed.fingerprint()


@pytest.mark.parametrize("amount", ["1", "1.0", "1.00", "1.000000", 1, 1.0])
def test_equal_amounts_have_one_fingerprint(amount: object) -> None:
    """Money has one canonical form, so a retry that writes 1.0 for 1.00 is the same request."""
    document = next(f.document for f in FIXTURES if f.id == "valid/TaskRequest/plan-jira.json")

    def fingerprint(value: object) -> str:
        return TaskRequest.parse({**document, "budget": {"max_cost_usd": value}}).fingerprint()

    assert fingerprint(amount) == fingerprint("1.00")
    assert fingerprint(amount) != fingerprint("1.01")


@pytest.mark.parametrize("amount", ["0", "-0", "0.00", "-0.0", "0E+2", 0, -0.0])
def test_zero_has_one_fingerprint(amount: object) -> None:
    document = next(f.document for f in FIXTURES if f.id == "valid/TaskRequest/plan-jira.json")

    def fingerprint(value: object) -> str:
        return TaskRequest.parse({**document, "budget": {"max_cost_usd": value}}).fingerprint()

    assert fingerprint(amount) == fingerprint("0")


JOURNEYS = dict(harness.journeys(ROOT))
GATE_CASES = dict(harness.gate_cases(ROOT))


def test_required_journeys_exist() -> None:
    assert set(JOURNEYS) >= {
        "plan-only",
        "execute-accepted",
        "execute-accepted-after-fix",
        "execute-blocked-mixed-manufacturers",
        "execute-accepted-paid-fallback",
        "execute-blocked-paid-fallback",
    }


@pytest.mark.parametrize("name", sorted(JOURNEYS))
def test_journey_tells_one_story(name: str) -> None:
    """The documents of one run agree, and the gate reaches the decision the result reports."""
    assert harness.check_journey(ROOT, JOURNEYS[name]) == []


@pytest.mark.parametrize("name", sorted(GATE_CASES))
def test_gate_decides_as_declared(name: str) -> None:
    """One trusted input or record changed; every document still validates; the gate decides.

    Nearly every case blocks. The few that do not show a change that must make no
    difference, and say so with an empty list.
    """
    case = GATE_CASES[name]
    assert case["patch"] or case.get("changed_paths"), "a gate case changes something"
    assert harness.check_gate_case(ROOT, case) is None


def test_gate_cases_are_not_vacuous() -> None:
    """The unmutated journey behind every gate case is accepted, or blocked for another reason."""
    for name, case in GATE_CASES.items():
        manifest = JOURNEYS[case["journey"]]
        assert manifest["expect"]["blockers"] == [], name
        unchanged = {"journey": case["journey"], "patch": {}, "blockers": []}
        assert harness.check_gate_case(ROOT, unchanged) is None, name


@pytest.mark.parametrize(
    ("document", "old", "new", "problem"),
    [
        ("TaskRequest/execute-jira-with-instructions.json", "OPS-1240", "OPS-1241", "fingerprint"),
        ("TaskContext/jira-and-openviking.json", '"gpt-codex"', '"gpt-codex-2"', "eligib"),
    ],
)
def test_journey_check_notices_documents_that_disagree(
    tmp_path_factory: pytest.TempPathFactory, document: str, old: str, new: str, problem: str
) -> None:
    import shutil

    root = tmp_path_factory.mktemp("journey")
    shutil.copytree(ROOT / "fixtures", root / "fixtures")
    path = root / "fixtures/v1/valid" / document
    assert old in path.read_text()
    path.write_text(path.read_text().replace(old, new))
    problems = harness.check_journey(root, JOURNEYS["execute-accepted"])
    assert any(problem in line for line in problems), problems
