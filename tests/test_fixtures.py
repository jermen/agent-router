"""Every fixture behaves as declared, under the models and under the JSON Schemas."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest
from conftest import ROOT
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from agent_router.contracts import CONTRACTS, TaskRequest, TaskResult, decide, harness
from agent_router.contracts.identity import RunIdentity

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


@pytest.mark.parametrize("program", ["/", "//"])
def test_the_root_is_no_vault_program_under_the_json_schema_either(program: str) -> None:
    """A consumer that only uses the exported schema refuses the root as the vault program, as
    the model does (ADR 0027)."""
    [root] = [f for f in FIXTURES if f.id.endswith("/vault-program-that-is-the-root.json")]
    document = _wire(root.document)
    assert isinstance(document, dict) and document["vault"]["program"] == "/"
    exported = json.loads((ROOT / "schemas/v1/LocalBindings.schema.json").read_text())
    validator = Draft202012Validator(exported)
    assert not validator.is_valid({**document, "vault": {**document["vault"], "program": program}})
    named = {**document, "vault": {**document["vault"], "program": "/usr/local/bin/vault-field"}}
    assert validator.is_valid(named)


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


@pytest.mark.parametrize(
    "moment",
    [
        "2026-12-02T10:03:00Z",
        "2026-12-02T10:03:00+00:00",
        "2026-12-02T11:03:00+01:00",
        "2026-12-02T02:03:00-08:00",
        "2026-12-02T15:48:00.000000+05:45",
    ],
)
def test_one_instant_has_one_digest(moment: str) -> None:
    """A timestamp has one form, so a record that comes back in local time is the same record."""
    document = next(f.document for f in FIXTURES if f.id == "valid/RunIdentity/root-execute.json")
    written = RunIdentity.parse({**document, "created_at": "2026-12-02T10:03:00Z"})
    again = RunIdentity.parse({**document, "created_at": moment})
    assert again == written and again.content_digest() == written.content_digest()
    assert json.loads(again.canonical_json())["created_at"] == "2026-12-02T10:03:00Z"
    later = RunIdentity.parse({**document, "created_at": "2026-12-02T10:03:01Z"})
    assert later.content_digest() != written.content_digest()
    with pytest.raises(ValidationError):
        RunIdentity.parse({**document, "created_at": "2026-12-02T10:03:00"})


@pytest.mark.parametrize("moment", ["9999-12-31T23:59:59-01:00", "0001-01-01T00:00:00+01:00"])
def test_a_moment_utc_has_no_date_for_is_an_invalid_document(moment: str) -> None:
    """The ends of the calendar, said in a zone that puts them outside it: refused as a field."""
    document = next(f.document for f in FIXTURES if f.id == "valid/RunIdentity/root-execute.json")
    with pytest.raises(ValidationError, match="created_at"):
        RunIdentity.parse({**document, "created_at": moment})
    for inside in ("9999-12-31T23:59:59Z", "0001-01-01T00:00:00Z", "9999-12-31T23:59:59+01:00"):
        assert (
            RunIdentity.parse({**document, "created_at": inside}).created_at.utcoffset() is not None
        )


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


def test_a_journey_under_a_restriction_reads_each_record_by_the_policy_it_names(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """A run the operator restricted on its way has records of two policies, in that order."""
    import shutil

    manifest = JOURNEYS["execute-accepted-restricted"]
    journey = harness.load_journey(ROOT, manifest)
    assert (journey.policy().version, journey.in_force().version) == ("3/1", "3/1/4")
    result, context = journey.result, journey.context
    assert result.plan is not None and result.risk is not None and result.gate is not None
    assert [
        context.eligibility.policy_version,
        result.plan.limits.policy_version,
        result.risk.effective.policy_version,
        result.gate.policy_version,
    ] == ["3/1", "3/1", "3/1/4", "3/1/4"]
    assert journey.named("3/1") == journey.policy()
    assert journey.named("3/1/4") == journey.in_force()
    assert journey.named("3/1/5") is None and journey.named("4/1") is None

    # Without the operator's later policy the same documents do not tell one story.
    alone = {key: value for key, value in manifest.items() if key != "later_policies"}
    disagreement = "gate: the recorded decision is not the one the gate reaches"
    assert disagreement in harness.check_journey(ROOT, alone)
    # With it, the run that was not assessed again is not one the gate accepts.
    stale = {**manifest, "result": "TaskResult/execute-accepted.json"}
    assert disagreement in harness.check_journey(ROOT, stale)

    # A record made before the restriction cannot name the policy after it
    # while a later one names the policy before.
    root = tmp_path_factory.mktemp("journey")
    shutil.copytree(ROOT / "fixtures", root / "fixtures")
    path = root / "fixtures/v1/valid/TaskContext/jira-and-openviking.json"
    assert path.read_text().count('"policy_version": "3/1"') == 1
    path.write_text(
        path.read_text().replace('"policy_version": "3/1"', '"policy_version": "3/1/4"')
    )
    assert harness.check_journey(root, manifest) == [
        "result: no record goes back to the policy before a restriction"
    ]


def test_a_restriction_that_was_taken_back_gives_the_run_its_policy_again() -> None:
    """Records follow each other as the policies did, and a policy can come back.

    The operator tightened the trusted policy and then said what it had said
    before. A journey names every trusted policy the run went on under, in
    order, and each record is read by the policy in force at its stage.
    """
    manifest = JOURNEYS["execute-accepted-restored"]
    journey = harness.load_journey(ROOT, manifest)
    assert [stage.version for stage in journey.stages()] == ["3/1", "3/1/4", "3/1"]
    assert journey.in_force() == journey.policy()
    result, context = journey.result, journey.context
    assert result.plan is not None and result.risk is not None and result.gate is not None
    names = [
        context.eligibility.policy_version,
        result.plan.limits.policy_version,
        result.risk.effective.policy_version,
        result.gate.policy_version,
    ]
    assert names == ["3/1/4", "3/1/4", "3/1", "3/1"]
    assert journey.follows(names) and result.gate.decision == "accepted"
    assert harness.check_journey(ROOT, manifest) == []

    # Without the trusted policy that took the restriction back, the same
    # records tell of a run that went back on its own.
    restricted_only = {**manifest, "later_policies": manifest["later_policies"][:1]}
    problems = harness.check_journey(ROOT, restricted_only)
    assert "result: no record goes back to the policy before a restriction" in problems
    assert "gate: the recorded decision is not the one the gate reaches" in problems
    # And with no later policy at all, the context and the plan are of no policy of the run.
    unrestricted = {key: value for key, value in manifest.items() if key != "later_policies"}
    problems = harness.check_journey(ROOT, unrestricted)
    assert "context: eligibility policy version" in problems
    assert "result: plan limits from policy" in problems

    # The order alone: a run moves through its stages one way.
    for told, possible in (
        (["3/1", "3/1/4", "3/1"], True),
        (["3/1", "3/1"], True),
        (["3/1/4", "3/1/4"], True),
        (["3/1/4", "3/1", "3/1/4"], False),
        (["3/1", "3/1/4", "3/1", "3/1/4"], False),
        # A name of no stage is refused where its record is read, not here.
        (["3/1/9", "3/1/4", "3/1"], True),
    ):
        assert journey.follows(told) is possible, told
    once = harness.load_journey(ROOT, JOURNEYS["execute-accepted-restricted"])
    assert once.follows(["3/1", "3/1/4"]) and not once.follows(["3/1/4", "3/1"])


def _copied(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The fixtures in a directory of their own, to change one document of a journey."""
    import shutil

    root = tmp_path_factory.mktemp("journey")
    shutil.copytree(ROOT / "fixtures", root / "fixtures")
    return root


def test_a_refusal_for_foreign_inputs_is_compared_as_it_was_recorded(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """The one decision a journey does not make again.

    The gate was given a registry that was not the run's and refused without
    looking at the candidate. The run's own documents answer another question,
    so the record is compared with what the manifest says the inputs were.
    """
    manifest = JOURNEYS["execute-blocked-foreign-inputs"]
    journey = harness.load_journey(ROOT, manifest)
    gate, candidate = journey.result.gate, journey.result.candidate()
    assert gate is not None and candidate is not None
    assert (gate.decision, gate.foreign_inputs) == ("blocked", ("registry",))
    assert decide(candidate, journey.gate_inputs()).decision == "accepted"
    assert harness.check_journey(ROOT, manifest) == []

    def told(**expect: list[str]) -> dict[str, object]:
        return {**manifest, "expect": expect}

    # A result does not choose this path for itself: the manifest names the inputs.
    assert harness.check_journey(ROOT, told(blockers=["stale_evidence"])) == [
        "gate: expected foreign inputs [], recorded ['registry']"
    ]
    other = told(blockers=["stale_evidence"], foreign_inputs=["trusted_policy"])
    assert harness.check_journey(ROOT, other) == [
        "gate: expected foreign inputs ['trusted_policy'], recorded ['registry']"
    ]
    assert harness.check_journey(ROOT, told(blockers=[], foreign_inputs=["registry"])) == [
        "gate: expected blockers [], recorded ['stale_evidence']"
    ]
    # Nor is an ordinary decision passed off as one: it would not be made again.
    ordinary = {**manifest, "result": "TaskResult/execute-accepted.json"}
    assert harness.check_journey(ROOT, ordinary) == [
        "gate: expected foreign inputs ['registry'], recorded []",
        "gate: expected blockers ['stale_evidence'], recorded []",
    ]

    # The refusal is of this run: it carries the pair the run pinned.
    root = _copied(tmp_path_factory)
    path = root / "fixtures/v1/valid" / manifest["result"]
    document = json.loads(path.read_text())
    assert document["gate"]["policy_version"] == "3/1"
    document["gate"]["policy_version"] = "4/1"
    path.write_text(json.dumps(document))
    assert harness.check_journey(root, manifest) == [
        "gate: a refusal for foreign inputs carries the run's accepted pair"
    ]
    # And it is there. A blocked result that reports the same code for a reason
    # of its own, without a gate's record, is not the refusal the manifest tells of.
    del document["gate"]
    path.write_text(json.dumps(document))
    assert TaskResult.parse(document).gate is None
    assert harness.check_journey(root, manifest) == [
        "gate: the refusal for foreign inputs is recorded"
    ]


def test_a_version_names_one_content_through_a_journey(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """A restriction and its reversal are two versions of the trusted policy."""
    manifest = JOURNEYS["execute-accepted-restored"]
    restricting, restoring = manifest["later_policies"]
    root = _copied(tmp_path_factory)
    path = root / "fixtures/v1/valid" / restoring
    assert path.read_text().count("version: '5'") == 1
    path.write_text(path.read_text().replace("version: '5'", "version: '4'"))
    assert harness.check_journey(root, manifest) == [
        "policies: version '4' of the trusted policy names two contents"
    ]
    # Coming by the same content under the same version again is no contradiction.
    again = {**manifest, "later_policies": [restricting, restricting, restoring]}
    assert harness.check_journey(ROOT, again) == []
    accepted = {**manifest, "later_policies": [restricting, manifest["trusted_policy"]]}
    assert harness.check_journey(ROOT, accepted) == []
    # The accepted version is one content as well: said again as it was it
    # restores the run's policy, and with a restriction under it, it is two.
    path.write_text(path.read_text().replace("version: '4'", "version: '3'"))
    assert harness.check_journey(root, manifest) == []
    path = root / "fixtures/v1/valid" / restricting
    path.write_text(path.read_text().replace("version: '4'", "version: '3'"))
    assert harness.check_journey(root, manifest)[0] == (
        "policies: version '3' of the trusted policy names two contents"
    )

    # The registry the run pinned is one content too.
    later = {**JOURNEYS["execute-accepted"], "registry_in_force": "ModelRegistry/later.yaml"}
    root = _copied(tmp_path_factory)
    pinned = root / "fixtures/v1/valid" / later["registry"]
    changed = pinned.read_text().replace("enabled: true", "enabled: false", 1)
    assert changed != pinned.read_text()
    (pinned.parent / "later.yaml").write_text(changed)
    assert "registry: the version the run pinned names two contents" in harness.check_journey(
        root, later
    )
    (pinned.parent / "later.yaml").write_text(pinned.read_text())
    assert harness.check_journey(root, later) == []


def test_the_risk_of_a_plan_is_of_a_policy_the_run_went_on_under(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """No gate reads a plan's risk assessment, so its policy is resolved where it is read."""
    manifest = JOURNEYS["plan-only"]
    assert harness.load_journey(ROOT, manifest).result.gate is None
    root = _copied(tmp_path_factory)
    path = root / "fixtures/v1/valid" / manifest["result"]
    document = json.loads(path.read_text())
    assert document["risk"]["effective"]["policy_version"] == "3/1"
    for unrelated in ("9/1", "3/1/4"):
        document["risk"]["effective"]["policy_version"] = unrelated
        path.write_text(json.dumps(document))
        assert harness.check_journey(root, manifest) == ["result: risk policy version"], unrelated
    # Under a later policy the journey names, the same record is the run's.
    restricted = {**manifest, "later_policies": ["TrustedPolicy/acme-approval-from-medium.yaml"]}
    assert "result: risk policy version" not in harness.check_journey(root, restricted)


def test_a_run_goes_on_only_under_a_policy_that_admits_its_caller_in_its_mode(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """A later policy that still leaves something may leave nothing for this run.

    Planning can stay allowed after execution was withdrawn, and a grant can
    keep its other people. The router does not take such a run further
    (``Configuration.refresh``), so a journey cannot tell of records under it.
    """
    manifest = JOURNEYS["execute-accepted-restricted"]
    refused = (
        "policies: version '4' of the trusted policy does not admit the run's caller in its mode"
    )
    withdrawn = {
        "allowed_modes:\n- plan\n- execute\n": "allowed_modes:\n- plan\n",
        "  principals:\n  - alice\n  - bob\n": "  principals:\n  - bob\n",
    }
    for old, new in withdrawn.items():
        root = _copied(tmp_path_factory)
        path = root / "fixtures/v1/valid" / manifest["later_policies"][0]
        assert path.read_text().count(old) == 1
        path.write_text(path.read_text().replace(old, new))
        assert refused in harness.check_journey(root, manifest), old

    # Also where no record was made under it. A journey names the policies the
    # run went on under, those it met where it was refreshed, and this cannot
    # be one of them. An operator's reload the run never met is left out: the
    # shipped journey is that history as well (``test_config.py``,
    # ``test_a_reload_a_run_never_met_is_no_part_of_its_history``).
    manifest = JOURNEYS["execute-accepted-restored"]
    restricting, restoring = manifest["later_policies"]
    root = _copied(tmp_path_factory)
    valid = root / "fixtures/v1/valid"
    old, new = next(iter(withdrawn.items()))
    between = (valid / restricting).read_text().replace(old, new).replace("'4'", "'5'")
    (valid / "TrustedPolicy/plan-only.yaml").write_text(between)
    (valid / restoring).write_text((valid / restoring).read_text().replace("'5'", "'6'"))
    passed = {
        **manifest,
        "later_policies": [restricting, "TrustedPolicy/plan-only.yaml", restoring],
    }
    assert harness.check_journey(root, passed) == [refused.replace("'4'", "'5'")]
    assert harness.check_journey(root, manifest) == []


def test_a_login_lost_on_the_way_is_judged_where_it_was_lost(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """Who may receive the data is decided on the machine as the context met it.

    The gate decides on the machine as it is when it is asked. A journey names
    both where they differ, and each record is compared with its own.
    """
    import shutil

    manifest = JOURNEYS["execute-blocked-login-lost"]
    journey = harness.load_journey(ROOT, manifest)
    assert journey.later_bindings is not None
    gate = journey.result.gate
    assert gate is not None and (gate.decision, gate.unbound) == ("blocked", ("gpt-codex",))
    assert "gpt-codex" in journey.context.eligibility.eligible_models
    assert journey.gate_inputs().unbound == {"gpt-codex", "gemini-cli"}
    assert harness.check_journey(ROOT, manifest) == []

    # On the machine of the context alone the gate has nothing against the patch.
    before = {key: value for key, value in manifest.items() if key != "later_bindings"}
    problems = harness.check_journey(ROOT, before)
    assert "gate: expected blockers ['policy_denied'], computed []" in problems
    assert "gate: the recorded decision is not the one the gate reaches" in problems
    # On the machine of the gate alone the context gave the data to a model without a login.
    after = {**before, "bindings": manifest["later_bindings"]}
    assert harness.check_journey(ROOT, after) == [
        "context: eligible models are those the registry, policy and bindings allow",
        "context: excluded models and their reasons",
    ]

    # A machine that no longer serves the caller does not go on with the run at all.
    root = tmp_path_factory.mktemp("journey")
    shutil.copytree(ROOT / "fixtures", root / "fixtures")
    path = root / "fixtures/v1/valid" / manifest["later_bindings"]
    assert path.read_text().count("principal: alice") == 1
    path.write_text(path.read_text().replace("principal: alice", "principal: bob"))
    assert harness.check_journey(root, manifest) == [
        "bindings: the principal is bound on this machine when the run ended"
    ]


def test_a_journey_shows_the_request_as_it_was_made_safe(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """Words that held a credential are shown redacted, and named by the words they were."""
    import shutil

    from agent_router.contracts.base import text_digest
    from agent_router.contracts.redaction import redact, tokens

    root = tmp_path_factory.mktemp("journey")
    shutil.copytree(ROOT / "fixtures", root / "fixtures")
    valid = root / "fixtures/v1/valid"
    words = "Move the staging load balancer first; password: hunter22"
    path = valid / "TaskRequest/plan-jira.json"
    request = json.loads(path.read_text())
    before = TaskRequest.parse(request).fingerprint()
    request["task"]["text"] = words
    path.write_text(json.dumps(request))
    after = TaskRequest.parse(request).fingerprint()
    for one in valid.rglob("*.json"):
        if before in one.read_text():
            one.write_text(one.read_text().replace(before, after))
    path = valid / "TaskContext/jira-only.json"
    context = json.loads(path.read_text())
    shown = redact(words)[0]
    item = {
        **context["items"][0],
        "id": "request",
        "source": {"kind": "user", "uri": "request:text", "revision": text_digest(words)},
        "digest": text_digest(shown),
        "tokens": tokens(shown),
        "redactions": 1,
        "text": shown,
    }
    context["items"].insert(0, item)
    context["tokens_used"] += item["tokens"]
    path.write_text(json.dumps(context))
    manifest = JOURNEYS["plan-only"]
    assert "hunter22" not in shown and harness.check_journey(root, manifest) == []
    # Other words under the same name are not what these words were made into.
    other = "Move the staging load balancer first."
    context["items"][0] = {**item, "text": other, "digest": text_digest(other)}
    path.write_text(json.dumps(context))
    assert "context: request text item" in harness.check_journey(root, manifest)
    # An older context names no words: it shows them as they are, or the gate could not
    # be given them (``TaskContext.requirements`` would ask for the words as written).
    context["items"][0] = {**item, "source": {"kind": "user", "uri": "request:text"}}
    path.write_text(json.dumps(context))
    assert "context: request text item" in harness.check_journey(root, manifest)
