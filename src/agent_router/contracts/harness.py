"""Executable contract harness: JSON Schema export, fixtures, scenarios, journeys.

Layout under the repository root::

    schemas/v1/<Contract>.schema.json      generated, committed, checked for drift
    fixtures/v1/valid/<Contract>/*         documents that must validate
    fixtures/v1/invalid/<Contract>/*.json  a valid base plus the mutation that breaks it
    fixtures/v1/scenarios/*.yaml           operation sequences with expected outcomes
    fixtures/v1/journeys/*.yaml            the documents of one run, which must agree
    fixtures/v1/gate/*.json                a journey plus a mutation and the blockers it causes

An invalid fixture names a valid document, a JSON-pointer patch and a fragment
of the expected error, so each one shows exactly one reason for rejection::

    {"why": "...", "base": "execute-accepted.json",
     "patch": [{"op": "replace", "path": "/deployed", "value": true}],
     "error": "deployed"}

``error`` is one fragment or a list of fragments that must all appear.

A scenario is a list of ledger operations with what each must answer. Results,
gate decisions and dispatches offered to the ledger are taken from valid
``TaskResult`` fixtures and bound to the scenario's run. A push is written with the
name of the head it pushes (``push-run-branch@head``, heads named in ``_world.yaml``).

A journey names the documents of one run. ``check_journey`` joins them and replays
the router's decisions (``agent_router.contracts.gate``) over what they record.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from pydantic import ValidationError

from . import CONTRACTS
from .api import ErrorCode
from .base import (
    Contract,
    Mode,
    RiskLevel,
    Role,
    UseMode,
    glob_matches,
    sensitivity_rank,
    text_digest,
)
from .gate import (
    GateInputs,
    decide,
    dispatch_blocker,
    produced_as_defined,
    push_blockers,
    recorded_dispatch_blockers,
    unshown_checks,
)
from .identity import ConfigVersions, Principal, RunIdentity
from .lifecycle import (
    Authority,
    Caller,
    Grant,
    GrantedWorkspace,
    LedgerError,
    LedgerStore,
    ProbeResult,
    ReferenceStore,
    Resolver,
)
from .plan import PlanLimits
from .project import (
    CheckDef,
    EffectivePolicy,
    LocalBindings,
    PolicyWideningError,
    ProjectConfig,
    ProjectPolicy,
    TrustedPolicy,
    effective_policy,
    restricted,
    source_allowed,
)
from .redaction import redact
from .registry import ModelRegistry
from .result import Candidate, CostSummary, GateDecision, TaskResult
from .review import ReviewResult
from .run import REPLAN, AgentRun, router_role
from .task import TaskContext, TaskRequest

SCHEMA_DIR = "schemas/v1"
FIXTURE_DIR = "fixtures/v1"
SCHEMA_ID = "urn:agent-router:schema:v1:{name}"


def describe(error: ValidationError) -> str:
    """Where and why a document was rejected, without echoing its values.

    A rejected document may be rejected because it contains a secret, so the
    input is never repeated in output that can end up in a terminal or a CI log.
    """
    lines = []
    for issue in error.errors(include_url=False, include_input=False, include_context=False):
        where = ".".join(str(part) for part in issue["loc"]) or "(document)"
        lines.append(f"{where}: {issue['msg']}")
    return "; ".join(lines)


# --- JSON Schema ------------------------------------------------------------------------------


def json_schemas() -> dict[str, dict[str, Any]]:
    """JSON Schema of every contract, for consumers that do not use this package.

    The schemas cover structure. Cross-field rules (an acyclic plan, evidence
    bound to the same revision, ...) are enforced by the models only.
    """
    schemas = {}
    for name, model in CONTRACTS.items():
        schema = model.model_json_schema(mode="validation")
        schemas[name] = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": SCHEMA_ID.format(name=name),
            **schema,
        }
    return schemas


def render_schema(schema: Mapping[str, Any]) -> str:
    return json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def write_schemas(root: Path) -> list[Path]:
    target = root / SCHEMA_DIR
    target.mkdir(parents=True, exist_ok=True)
    written = []
    for name, schema in json_schemas().items():
        path = target / f"{name}.schema.json"
        path.write_text(render_schema(schema), encoding="utf-8")
        written.append(path)
    return written


def schema_drift(root: Path) -> list[str]:
    """Names of committed schemas that differ from the models."""
    target = root / SCHEMA_DIR
    expected = {f"{name}.schema.json": render_schema(s) for name, s in json_schemas().items()}
    present = {path.name for path in target.glob("*.schema.json")} if target.is_dir() else set()
    drift = [name for name in sorted(present - set(expected))]
    for name, text in sorted(expected.items()):
        path = target / name
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            drift.append(name)
    return drift


# --- fixtures ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Fixture:
    contract: str
    path: Path
    valid: bool
    document: Any
    why: str = ""
    error: tuple[str, ...] = ()

    @property
    def id(self) -> str:
        return f"{'valid' if self.valid else 'invalid'}/{self.contract}/{self.path.name}"


def _load(path: Path) -> Any:
    text = path.read_text(encoding="utf-8")
    return yaml.safe_load(text) if path.suffix in (".yaml", ".yml") else json.loads(text)


def apply_patch(document: Any, patch: list[Mapping[str, Any]]) -> Any:
    """Apply ``add``/``replace``/``remove`` operations addressed by JSON pointer."""
    result = copy.deepcopy(document)
    for operation in patch:
        parts = [
            part.replace("~1", "/").replace("~0", "~")
            for part in operation["path"].lstrip("/").split("/")
        ]
        parent = result
        for part in parts[:-1]:
            parent = parent[int(part)] if isinstance(parent, list) else parent[part]
        last: Any = parts[-1]
        kind = operation["op"]
        if isinstance(parent, list):
            if kind == "add":
                parent.insert(len(parent) if last == "-" else int(last), operation["value"])
            elif kind == "replace":
                parent[int(last)] = operation["value"]
            elif kind == "remove":
                del parent[int(last)]
            else:
                raise ValueError(f"unsupported patch operation '{kind}'")
        elif kind in ("add", "replace"):
            if kind == "replace" and last not in parent:
                raise KeyError(f"cannot replace missing key '{last}'")
            parent[last] = operation["value"]
        elif kind == "remove":
            del parent[last]
        else:
            raise ValueError(f"unsupported patch operation '{kind}'")
    return result


def fixtures(root: Path) -> Iterator[Fixture]:
    base = root / FIXTURE_DIR
    for path in sorted((base / "valid").glob("*/*")):
        if path.suffix in (".json", ".yaml", ".yml"):
            yield Fixture(path.parent.name, path, True, _load(path))
    for path in sorted((base / "invalid").glob("*/*.json")):
        spec = _load(path)
        contract = path.parent.name
        if "document" in spec:
            document = spec["document"]
        else:
            document = _load(base / "valid" / contract / spec["base"])
        document = apply_patch(document, spec.get("patch", []))
        error = spec["error"]
        fragments = (error,) if isinstance(error, str) else tuple(error)
        yield Fixture(contract, path, False, document, spec["why"], fragments)


def check_fixture(fixture: Fixture) -> str | None:
    """Return a problem description, or ``None`` when the fixture behaves as declared."""
    model = CONTRACTS.get(fixture.contract)
    if model is None:
        return f"unknown contract '{fixture.contract}'"
    try:
        model.parse(fixture.document)
    except ValidationError as error:
        reason = describe(error)
        if fixture.valid:
            return f"expected to validate: {reason}"
        missing = [fragment for fragment in fixture.error if fragment not in reason]
        if missing or not fixture.error:
            return f"rejected for another reason than {list(fixture.error)}: {reason}"
        return None
    return None if fixture.valid else f"expected rejection ({fixture.why}) but it validated"


# --- lifecycle scenarios ----------------------------------------------------------------------

_START = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
_VERSIONS = ConfigVersions(
    router="0.1.0",
    registry="2026.12.1",
    trusted_policy="3",
    project_config="1",
    project_policy="1",
    client_bundle="0.1.0",
)

StoreFactory = Callable[[Authority, ConfigVersions, Resolver, timedelta], LedgerStore]


def reference_store(
    authority: Authority, versions: ConfigVersions, resolve: Resolver, retention: timedelta
) -> LedgerStore:
    return ReferenceStore(authority, versions, resolve, retention)


def load_world(root: Path) -> dict[str, Any]:
    """The shared world of the scenarios, with its result templates loaded."""
    base = root / FIXTURE_DIR
    world: dict[str, Any] = _load(base / "scenarios" / "_world.yaml")
    world["results"] = {
        name: _load(base / "valid" / path) for name, path in world.get("results", {}).items()
    }
    return world


def scenarios(root: Path) -> Iterator[tuple[str, dict[str, Any]]]:
    for path in sorted((root / FIXTURE_DIR / "scenarios").glob("*.yaml")):
        if not path.name.startswith("_"):
            yield path.stem, _load(path)


def _authority(world: Mapping[str, Any]) -> Authority:
    authority: dict[tuple[str, str], tuple[Grant, ...]] = {}
    for entry in world["grants"]:
        grant = Grant(
            project=entry["project"],
            modes=frozenset(Mode(mode) for mode in entry["modes"]),
            workspaces=tuple(GrantedWorkspace(**workspace) for workspace in entry["workspaces"]),
        )
        for caller in entry["callers"]:
            principal = world["callers"][caller]["principal"]
            key = (principal["tenant"], principal["id"])
            authority[key] = (*authority.get(key, ()), grant)
    return authority


def _resolver(world: Mapping[str, Any]) -> Resolver:
    """The scenario world's file system: symbolic links and repository top levels."""
    links: Mapping[str, str] = world.get("filesystem", {}).get("symlinks", {})
    roots = {PurePosixPath(root) for root in world.get("filesystem", {}).get("repositories", [])}

    def resolve(cwd: str) -> str | None:
        path = PurePosixPath(cwd)
        for link, target in links.items():
            if path == PurePosixPath(link) or PurePosixPath(link) in path.parents:
                path = PurePosixPath(target) / path.relative_to(link)
        containing = [root for root in roots if path == root or root in path.parents]
        return str(max(containing, key=lambda root: len(root.parts))) if containing else None

    return resolve


def rebind(template: Any, run_id: str) -> Any:
    """A result template with the template's run ID replaced by the scenario's run."""
    original = template["run_id"]

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            return {key: walk(value) for key, value in node.items()}
        if isinstance(node, list):
            return [walk(value) for value in node]
        # Also inside other values: the run branch is named after the run.
        return node.replace(original, run_id) if isinstance(node, str) else node

    return walk(template)


def world_store(
    world: Mapping[str, Any],
    factory: StoreFactory = reference_store,
    retention: timedelta = timedelta(days=7),
) -> LedgerStore:
    """A fresh store for the scenario world: its grants, versions and file system."""
    return factory(_authority(world), _VERSIONS, _resolver(world), retention)


def _summary(result: TaskResult, names: Mapping[str, str]) -> dict[str, Any]:
    """What a scenario may expect of a returned result."""
    measured = result.cost.measured.usd
    return {
        "status": result.status,
        "blockers": [blocker.code for blocker in result.blockers],
        "failure": result.error.code if result.error else None,
        "actions": {
            _action_label(action.key, action.revision, names): action.state
            for action in result.external_actions
        },
        "has_plan": result.plan is not None,
        "has_patch": result.patch is not None,
        "agent_runs": len(result.agent_runs),
        "measured_usd": str(measured) if measured is not None else None,
        "unknown_usage": result.cost.unknown_usage_runs,
    }


def _action_label(key: str, revision: str | None, names: Mapping[str, str]) -> str:
    """``push-run-branch@head``: a push is named with the revision it pushed."""
    return key if revision is None else f"{key}@{names.get(revision, revision)}"


def _dispatches(template: Mapping[str, Any], step: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The dispatches of a result template a step names, or all of them.

    ``node`` with an optional ``attempt`` names one; ``nodes`` names several, a
    later attempt written ``integrate#2``.
    """
    if "node" in step:
        wanted = [(step["node"], int(step.get("attempt", 1)))]
    elif "nodes" in step:
        wanted = [
            (name.partition("#")[0], int(name.partition("#")[2] or 1)) for name in step["nodes"]
        ]
    else:
        return list(template.get("agent_runs", ()))
    recorded = {(run["node"], run["attempt"]): run for run in template.get("agent_runs", ())}
    if missing := [key for key in wanted if key not in recorded]:
        raise ValueError(f"the result template has no dispatch {missing}")
    return [recorded[key] for key in wanted]


def opened(document: Mapping[str, Any]) -> dict[str, Any]:
    """A recorded dispatch as it was when it was authorized: running, nothing reported yet."""
    ended = ("error", "usage", "artifacts", "finished_at")
    model = {key: value for key, value in document["model"].items() if key != "actual_model"}
    kept = {key: value for key, value in document.items() if key not in ended}
    return {**kept, "state": "running", "model": model}


def run_scenario(
    scenario: Mapping[str, Any],
    world: Mapping[str, Any],
    factory: StoreFactory = reference_store,
) -> list[str]:
    """Run one scenario against a ledger store; returns the list of mismatches."""
    retention = timedelta(seconds=scenario.get("retention_s", 7 * 24 * 3600))
    store = world_store(world, factory, retention)
    ledger = store.open()
    callers = {
        name: Caller(Principal.parse(spec["principal"]), spec.get("lineage_depth", 0))
        for name, spec in world["callers"].items()
    }
    revisions: Mapping[str, str] = world.get("revisions", {})
    names = {revision: name for name, revision in revisions.items()}
    runs: dict[str, str] = {}
    now = _START
    problems: list[str] = []

    def execute(step: Mapping[str, Any]) -> dict[str, Any]:
        nonlocal ledger
        op = step["op"]
        run_id = runs.get(step.get("run", ""), step.get("run_id", "run_" + "f" * 32))
        head = revisions.get(step["head"], step["head"]) if "head" in step else None
        # A record is offered for the step's run, or (``made_for``) is another run's.
        owner = runs[step["made_for"]] if "made_for" in step else run_id
        template = rebind(world["results"][step["result"]], owner) if "result" in step else {}
        if op == "submit":
            document = {**world["requests"][step["request"]], **step.get("override", {})}
            submitted = ledger.submit(callers[step["as"]], TaskRequest.parse(document), now)
            return submitted.model_dump(mode="json")
        if op == "status":
            return ledger.status(callers[step["as"]], run_id, now).model_dump(mode="json")
        if op == "result":
            result = ledger.result(callers[step["as"]], run_id, now)
            # What a reconnecting client receives must pass the public contract.
            returned = TaskResult.parse(result.model_dump(mode="json"))
            if returned.run_id != run_id:
                raise LedgerError(ErrorCode.INTERNAL, "the result belongs to another run")
            return _summary(returned, names)
        if op == "cancel":
            return ledger.cancel(callers[step["as"]], run_id, now).model_dump(mode="json")
        if op == "request":
            return ledger.request(run_id).model_dump(mode="json")
        if op == "start":
            return {"state": ledger.start(run_id, now).value}
        if op == "queued":
            known = {recorded: name for name, recorded in runs.items()}
            return {"queued": [known.get(waiting, waiting) for waiting in ledger.queued()]}
        if op == "dispatch":
            for document in _dispatches(template, step):
                ledger.authorize_dispatch(run_id, AgentRun.parse(opened(document)))
            return {"dispatched": True}
        if op == "record_run":
            left_out = step.get("without", ())
            for document in _dispatches(template, step):
                kept = {key: value for key, value in document.items() if key not in left_out}
                ledger.record_agent_run(run_id, AgentRun.parse(kept))
            return {"recorded": True}
        if op == "work":
            # Each dispatch is authorized, runs and reports in, one after another.
            selected = _dispatches(template, step)
            for document in selected:
                ledger.authorize_dispatch(run_id, AgentRun.parse(opened(document)))
                ledger.record_agent_run(run_id, AgentRun.parse(document))
            return {"worked": len(selected)}
        if op == "record_gate":
            decision = GateDecision.parse(template["gate"])
            ledger.record_gate(run_id, decision)
            return {"gate": decision.decision}
        if op == "finish":
            return {"state": ledger.finish(run_id, TaskResult.parse(template), now).value}
        if op == "begin_action":
            return {"action": ledger.begin_action(run_id, step["key"], head)}
        if op == "resolve_action":
            return {"action": ledger.resolve_action(run_id, step["key"], step["outcome"], head)}
        if op == "restart":
            # A new process takes over the same store; the old ledger is gone.
            probes: Mapping[str, ProbeResult] = step.get("probe", {})

            def probe(_run: str, key: str, revision: str | None) -> ProbeResult:
                return probes.get(_action_label(key, revision, names), "unknown")

            ledger = store.open()
            ledger.recover(now, probe)
            return {"recovered": True}
        raise ValueError(f"unknown scenario operation '{op}'")

    for index, step in enumerate(scenario["steps"], start=1):
        now += timedelta(seconds=step.get("after_s", 1))
        expect = step.get("expect", {})
        label = f"step {index} ({step['op']})"
        try:
            observed = execute(step)
        except LedgerError as error:
            observed = {"error": error.code.value}
        except ValidationError:
            observed = {"error": ErrorCode.INVALID_REQUEST.value}
        if "save_run" in step and "run_id" in observed:
            runs[step["save_run"]] = observed["run_id"]
        for key, wanted in expect.items():
            if key == "run":
                wanted, key = runs[wanted], "run_id"
            if observed.get(key) != wanted:
                problems.append(f"{label}: expected {key}={wanted!r}, got {observed.get(key)!r}")
        if "error" in observed and "error" not in expect:
            problems.append(f"{label}: unexpected error {observed['error']!r}")
    return problems


# --- journeys ---------------------------------------------------------------------------------

#: The documents of one run, by role, and the contract each one is.
JOURNEY_DOCUMENTS: dict[str, type[Contract]] = {
    "request": TaskRequest,
    "identity": RunIdentity,
    "context": TaskContext,
    "result": TaskResult,
    "project": ProjectConfig,
    "project_policy": ProjectPolicy,
    "trusted_policy": TrustedPolicy,
    "registry": ModelRegistry,
    "bindings": LocalBindings,
}

#: What changed while the run was going, where a journey tells of that: every
#: later trusted policy the run went on under, in order, the registry as it was
#: when the run ended, and the machine's bindings as they were then. A run meets
#: the operator's policy where it is refreshed, before a dispatch and for the
#: hand-over (``Configuration.refresh``). A policy that came and went between
#: two of those moments is no part of the run's history and is not named.
JOURNEY_LATER: dict[str, type[Contract]] = {
    "later_policies": TrustedPolicy,
    "registry_in_force": ModelRegistry,
    "later_bindings": LocalBindings,
}
#: The roles of a manifest that name several documents, in order.
JOURNEY_LISTS = frozenset({"later_policies"})


@dataclass(frozen=True)
class Journey:
    """One run told by all of its documents.

    A run is accepted under one policy and goes on under what the operator's
    documents of each later moment leave of it (ADR 0009): less, or the whole
    of it again when a restriction was taken back. Each record names the policy
    it was made under and is read by that one (``named``), and the records
    follow each other as the policies did (``follows``).

    The machine is of a moment as well. The context was built on the logins
    the machine had then (``bindings``); the gate decides on those it has when
    it is asked (``later_bindings``, where they differ).
    """

    request: TaskRequest
    identity: RunIdentity
    context: TaskContext
    result: TaskResult
    project: ProjectConfig
    project_policy: ProjectPolicy
    trusted_policy: TrustedPolicy
    registry: ModelRegistry
    bindings: LocalBindings
    use_mode: UseMode
    #: What the final diff touches. The diff itself is not part of any document.
    changed_paths: frozenset[str]
    #: The later trusted policies the run went on under, in the order it met them.
    later_policies: tuple[TrustedPolicy, ...] = ()
    registry_in_force: ModelRegistry | None = None
    later_bindings: LocalBindings | None = None

    def policy(self) -> EffectivePolicy:
        """The policy the run was accepted under."""
        return effective_policy(self.trusted_policy, self.project_policy, self.project)

    def stages(self) -> tuple[EffectivePolicy, ...]:
        """The policies the run went on under, in order, the accepted one first.

        Each later one is what that trusted policy leaves of the accepted
        policy, never of the stage before it: a restriction that is taken back
        gives the run its accepted policy again, under the accepted name.

        Raises ``ValueError`` when a later trusted policy leaves nothing: such
        a run does not go on, and has no further records to tell of. Neither
        does one whose caller or mode a later policy no longer admits; that is
        compared where the run's identity is (``check_journey``).
        """
        accepted = self.policy()
        stages = [accepted]
        for trusted in self.later_policies:
            left = restricted(accepted, trusted)
            if left is None:
                raise ValueError("a later trusted policy leaves the run nothing to go on under")
            stages.append(left)
        return tuple(stages)

    def in_force(self) -> EffectivePolicy:
        """The policy the run ended under: the accepted one, or what was left of it."""
        return self.stages()[-1]

    def named(self, policy_version: str) -> EffectivePolicy | None:
        """The policy one of the run's records names, or ``None`` when it is none of the run's."""
        return next((policy for policy in self.stages() if policy.version == policy_version), None)

    def follows(self, names: Sequence[str]) -> bool:
        """Whether records that name these policies, in this order, tell of this run.

        A record is made under the policy in force at its moment, and the run
        moves through its stages one way. Several records may be of one stage
        and a stage may leave no record. A name no stage has is not judged
        here: whichever record carries it is refused for that on its own.
        """
        stages = [stage.version for stage in self.stages()]
        at = 0
        for name in names:
            if name not in stages:
                continue
            while at < len(stages) and stages[at] != name:
                at += 1
            if at == len(stages):
                return False
        return True

    def gate_inputs(self) -> GateInputs:
        return GateInputs.for_run(
            request=self.request,
            identity=self.identity,
            context=self.context,
            project=self.project,
            policy=self.in_force(),
            accepted=self.policy(),
            registry=self.registry,
            in_force=self.registry_in_force,
            bindings=self.later_bindings or self.bindings,
            changed_paths=self.changed_paths,
        )


def journeys(root: Path) -> Iterator[tuple[str, dict[str, Any]]]:
    for path in sorted((root / FIXTURE_DIR / "journeys").glob("*.yaml")):
        yield path.stem, _load(path)


def load_journey(
    root: Path, manifest: Mapping[str, Any], patches: Mapping[str, Any] | None = None
) -> Journey:
    """Parse the documents a journey names, optionally mutated (see ``gate_cases``).

    A role that names several documents is patched as the list of them: the
    path of an operation starts with the position of the document it is for.
    """
    parsed: dict[str, Any] = {}
    valid = root / FIXTURE_DIR / "valid"
    for role, model in (JOURNEY_DOCUMENTS | JOURNEY_LATER).items():
        if role in JOURNEY_LATER and role not in manifest:
            continue
        changes = (patches or {}).get(role, [])
        if role in JOURNEY_LISTS:
            documents = apply_patch([_load(valid / name) for name in manifest[role]], changes)
            parsed[role] = tuple(model.parse(document) for document in documents)
        else:
            parsed[role] = model.parse(apply_patch(_load(valid / manifest[role]), changes))
    return Journey(
        **parsed,
        use_mode=UseMode(manifest.get("use_mode", "personal_interactive")),
        changed_paths=frozenset(manifest.get("changed_paths", ())),
    )


def schedule_problems(
    result: TaskResult, max_parallel: int, required: Sequence[CheckDef] = ()
) -> list[str]:
    """Where the recorded times could not have happened under the plan and its limits.

    ``required`` are the checks the project requires for the repository, with
    the runner it defines for each (``GateInputs.required_checks``).

    A node runs after the nodes it depends on, an attempt after the one before
    it, a fallback after the attempt it replaces, a revision of finished work
    after a review that asked for changes to the revision that had gone through
    every required check, a check after the diff it checks, a
    reviewer after the evidence it was given, never more dispatches at once than
    policy allows, and nothing after the result. A review given the result of a
    required CI job had it of a head the run pushed: a pipeline tests what it was
    sent, a part's revision as much as the final one (ADR 0022).
    """
    problems: list[str] = []
    timed = [run for run in result.agent_runs if run.started_at and run.finished_at]
    by_id = {run.agent_run_id: run for run in result.agent_runs}
    attempts: dict[str, list[AgentRun]] = {}
    for run in sorted(timed, key=lambda run: run.attempt):
        attempts.setdefault(run.node, []).append(run)

    def ended(run: AgentRun) -> datetime:
        assert run.finished_at is not None  # every timed run has both times
        return run.finished_at

    def revisions(run: AgentRun) -> set[tuple[str | None, str | None, str]]:
        """Base, head and digest of every diff a dispatch produced."""
        return {
            (artifact.base_revision, artifact.head_revision, artifact.digest)
            for artifact in run.artifacts
            if artifact.kind == "diff"
        }

    #: The heads the run branch held: a push that was confirmed.
    pushed = {
        action.revision
        for action in result.external_actions
        if action.key == "push-run-branch" and action.state == "confirmed"
    }

    def submitted(review: ReviewResult, before: datetime) -> bool:
        """Whether a review is of the revision the run had handed over by then.

        The revision is a diff of the dispatch that last produced one, with that
        base and head. The runner the project defines for each required check
        had returned its result for exactly this base, head and diff before the
        review was recorded, and the run had pushed the head when one of those
        checks is a CI job: a pipeline tests what it was sent. A job the project
        does not require has no say, and neither has whatever ran on a draft
        that was kept beside the revision.
        """
        subject = review.subject
        authors = [run for run in timed if revisions(run) and ended(run) <= before]
        newest = max((ended(run) for run in authors), default=None)
        current = {
            revision for run in authors if ended(run) == newest for revision in revisions(run)
        }
        if (subject.base_revision, subject.head_revision, subject.diff_digest) not in current:
            return False
        if any(check.ci_job for check in required) and subject.head_revision not in pushed:
            return False
        return all(
            any(
                produced_as_defined(item, check)
                and item.subject == subject
                and item.finished_at <= review.created_at
                for item in result.evidence
            )
            for check in required
        )

    def finished(node: str, before: datetime) -> bool:
        return any(
            run.node == node and run.state == "succeeded" and run.finished_at <= before
            for run in timed
            if run.finished_at is not None
        )

    #: Every diff a dispatch produced, and when it existed.
    produced = {
        artifact.digest: run.finished_at
        for run in timed
        if run.finished_at is not None
        for artifact in run.artifacts
        if artifact.kind == "diff"
    }
    plan = result.plan
    depends = {node.id: node.depends_on for node in plan.nodes} if plan else {}
    planned_by_model = plan is not None and plan.origin.source == "model"
    # A plan made after an investigation (ADR 0025): the investigation's nodes follow the first
    # planner, the planner asked again follows all of them, and the plan's nodes follow it.
    investigation = result.investigation
    looked = {node.id: node.depends_on for node in investigation.nodes} if investigation else {}
    for run in timed:
        assert run.started_at is not None and run.finished_at is not None
        if run.finished_at < run.started_at:
            problems.append(f"schedule: '{run.node}' finishes before it starts")
        before = [*depends.get(run.node, ()), *looked.get(run.node, ())]
        if run.node == "plan" or (run.node in depends and not planned_by_model):
            before.append("classify")
        elif run.node in looked:
            before.append("plan")
        elif run.node == REPLAN and run.role is Role.PLANNER:
            before.extend(looked or depends)
        elif run.node in depends:
            before.append(REPLAN if investigation else "plan")
        for dependency in before:
            if not finished(dependency, run.started_at):
                problems.append(f"schedule: '{run.node}' starts before '{dependency}' has finished")
        if run.node == "reassess" and not any(
            other.workspace.writable
            and other.state == "succeeded"
            and other.finished_at
            and other.finished_at <= run.started_at
            for other in timed
        ):
            problems.append("schedule: risk is reassessed before any writer has finished")
        earlier = [other for other in attempts[run.node] if other.attempt < run.attempt]
        last = earlier[-1] if earlier else None
        if last is not None and last.finished_at is not None:
            if last.finished_at > run.started_at:
                problems.append(
                    f"schedule: attempt {run.attempt} of '{run.node}' starts before the one before"
                )
            # Work that succeeded is done again only because a review asked for
            # changes to the revision the run had submitted then.
            asked = any(
                review.opinion.verdict == "request_changes"
                and review.created_at <= run.started_at
                and submitted(review, run.started_at)
                for review in result.reviews
            )
            if last.state == "succeeded" and run.workspace.writable and not asked:
                problems.append(f"schedule: '{run.node}' is revised before a review asked for it")
        previous = by_id.get(run.fallback_of) if run.fallback_of else None
        # A planner's answer the router could not take is replaced as a failure is.
        replaceable = ("failed", "succeeded") if run.role is Role.PLANNER else ("failed",)
        if previous is not None and not (
            previous.state in replaceable
            and previous.finished_at is not None
            and previous.finished_at <= run.started_at
        ):
            problems.append(f"schedule: fallback of '{run.node}' starts before the attempt failed")

    edges = sorted(
        [(run.started_at, 1) for run in timed] + [(run.finished_at, -1) for run in timed],
        key=lambda edge: (edge[0], edge[1]),
    )
    running = peak = 0
    for _at, change in edges:
        running += change
        peak = max(peak, running)
    if peak > max_parallel:
        problems.append(f"schedule: {peak} dispatches at once, policy allows {max_parallel}")

    evidence = {item.evidence_id: item for item in result.evidence}
    for item in result.evidence:
        made = produced.get(item.subject.diff_digest)
        if made is None or item.started_at < made:
            problems.append(f"schedule: check '{item.check}' starts before its diff exists")
    for review in result.reviews:
        unpushed = {
            evidence[i].subject.head_revision
            for i in review.inputs.evidence
            if i in evidence
            and any(check.ci_job and produced_as_defined(evidence[i], check) for check in required)
        } - pushed
        if unpushed:
            problems.append(
                "schedule: a review is given a CI job's result of a head the run had not pushed"
            )
        reviewer = by_id.get(review.reviewer.agent_run_id)
        given = [evidence[i].finished_at for i in review.inputs.evidence if i in evidence]
        if reviewer is None or reviewer.started_at is None or reviewer.finished_at is None:
            continue
        if any(at > reviewer.started_at for at in given):
            problems.append("schedule: a reviewer starts before the evidence it was given exists")
        if review.created_at < reviewer.finished_at:
            problems.append("schedule: a review is recorded before its reviewer has finished")
    ends = [
        *(run.finished_at for run in timed if run.finished_at),
        *(item.finished_at for item in result.evidence),
        *(review.created_at for review in result.reviews),
    ]
    if any(at > result.finished_at for at in ends):
        problems.append("schedule: the result is finished before its work")
    return problems


def unshown_evidence(result: TaskResult, required: Sequence[CheckDef]) -> list[str]:
    """The reviews given no evidence of a required check of the revision they read.

    A reviewer is given evidence of every required check of the revision it
    reads, from the runner the project defines for it (``required``): without
    it, none is started (``review_evidence``). A review of one part's work of a
    split plan as much as one of all of it (ADR 0022).
    """
    nodes = {run.agent_run_id: run.node for run in result.agent_runs}
    problems: list[str] = []
    for review in result.reviews:
        unproven = unshown_checks(review, result.evidence, required)
        if unproven:
            node = nodes.get(review.reviewer.agent_run_id, review.reviewer.agent_run_id)
            problems.append(
                f"schedule: '{node}' starts without evidence of {', '.join(unproven)} of the "
                "revision it reads"
            )
    return problems


def check_journey(root: Path, manifest: Mapping[str, Any]) -> list[str]:
    """Everything in which the documents of one run fail to agree with each other.

    Each document is valid on its own. This is the check that they tell one
    story: the request is the one the identity fingerprints, every model that
    ran is in the pinned registry, bound on this machine and eligible, the plan
    was carried out in a possible order, and the gate reaches the decision the
    result reports.

    A record is read by the policy it names. In a run the operator restricted
    on its way, the context and the plan were made under the accepted policy
    and stay valid under it; the gate decides under what is in force at the
    end, and finds what the earlier records lack for that. The same holds for
    the machine: who could receive the data was decided on the logins it had
    when the context was built, and the gate decides on those it has at the end.

    One decision is not made again here. A gate that was given inputs which
    were not the run's refused without looking at the candidate, and the run's
    own documents answer another question (ADR 0009). The manifest says which
    inputs those were (``expect.foreign_inputs``), and the recorded refusal is
    compared with that. A result cannot choose this path for itself: without
    the manifest's word a decision that names foreign inputs is a problem.
    """
    try:
        journey = load_journey(root, manifest)
        policy = journey.policy()
    except ValidationError as error:
        return [f"a document does not validate: {describe(error)}"]
    except PolicyWideningError as error:
        return [str(error)]
    problems: list[str] = []

    def expect(condition: bool, message: str) -> None:
        if not condition:
            problems.append(message)

    request, identity, context, result = (
        journey.request,
        journey.identity,
        journey.context,
        journey.result,
    )
    versions = identity.config_versions
    level = RiskLevel(result.risk.effective.risk) if result.risk is not None else None

    # A version names one content. A restriction and its reversal are two
    # versions of the trusted policy, and a registry that changed has another.
    known: dict[str, TrustedPolicy] = {}
    for trusted in (journey.trusted_policy, *journey.later_policies):
        expect(
            known.setdefault(trusted.version, trusted) == trusted,
            f"policies: version '{trusted.version}' of the trusted policy names two contents",
        )
    later_registry = journey.registry_in_force
    expect(
        later_registry is None
        or later_registry.version != journey.registry.version
        or later_registry == journey.registry,
        "registry: the version the run pinned names two contents",
    )

    # Request and identity.
    expect(request.fingerprint() == identity.request_fingerprint, "identity: request fingerprint")
    expect(request.idempotency_key == identity.idempotency_key, "identity: idempotency key")
    expect(
        request.mode == identity.mode and identity.selected_by(request.project),
        "identity: mode",
    )
    cwd, root_path = PurePosixPath(request.workspace.cwd), PurePosixPath(identity.workspace.root)
    expect(cwd == root_path or root_path in cwd.parents, "identity: workspace contains the cwd")
    expect(identity.principal.tenant == policy.tenant, "identity: tenant of the trusted policy")
    expect(identity.principal.id in policy.principals, "identity: principal is granted the project")
    expect(identity.mode in policy.allowed_modes, "identity: mode allowed by policy")
    expect(
        (versions.registry, versions.trusted_policy, versions.project_policy)
        == (journey.registry.version, policy.trusted_version, policy.project_version)
        and versions.project_config == policy.config_version,
        "identity: pinned configuration versions",
    )
    expect(
        identity.workspace.repository in {repo.id for repo in journey.project.repositories},
        "identity: repository of the project",
    )

    expect(context.run_id == identity.run_id, "context: run")
    expect(context.request_fingerprint == identity.request_fingerprint, "context: request")
    try:
        inputs = journey.gate_inputs()
    except ValueError as error:
        # Not the documents of one run: there is nothing further to compare.
        return [*problems, str(error)]

    # This machine: the principal and the workspace are bound here, from the
    # first record to the last. A run whose caller or workspace the machine no
    # longer serves does not go on (``Configuration.refresh``).
    machine = {"": journey.bindings}
    if journey.later_bindings is not None:
        machine[" when the run ended"] = journey.later_bindings
    for when, bindings in machine.items():
        expect(
            any(
                (bound.principal, bound.tenant)
                == (identity.principal.id, identity.principal.tenant)
                for bound in bindings.identities
            ),
            f"bindings: the principal is bound on this machine{when}",
        )
        expect(
            any(
                (workspace.repository, workspace.path)
                == (identity.workspace.repository, identity.workspace.root)
                for project in bindings.projects
                if project.project == identity.project
                for workspace in project.workspaces
            ),
            f"bindings: the workspace is bound to the project on this machine{when}",
        )
    # Who may receive the data was decided on the machine as the context met it.
    bindings = journey.bindings

    # Context: what was read, and who may see it.
    expect(context.tenant == policy.tenant, "context: tenant")
    expect(context.token_budget <= journey.project.context.token_budget, "context: token budget")
    by_kind = {(item.source.kind, item.source.uri): item for item in context.items}
    if request.task.text is not None:
        user = by_kind.get(("user", "request:text"))
        # The words as they were made safe to show, named by the words they were made from.
        expect(
            user is not None
            and (
                (
                    user.source.revision == text_digest(request.task.text)
                    and user.text == redact(request.task.text)[0]
                )
                # An older context names no words: its text must be the words themselves,
                # as the gate then requires them (``TaskContext.requirements``).
                or (user.source.revision is None and user.text == request.task.text)
            ),
            "context: request text item",
        )
    if request.task.jira_key is not None:
        issue = ("jira", f"jira:{request.task.jira_key}")
        omitted = {(o.source.kind, o.source.uri) for o in context.omitted}
        expect(issue in by_kind or issue in omitted, "context: the Jira issue of the request")
        expect(
            issue not in by_kind or by_kind[issue].purpose == "requirement",
            "context: the Jira issue of the request is a requirement",
        )
    eligibility = context.eligibility
    named = journey.named(eligibility.policy_version)
    expect(named is not None, "context: eligibility policy version")
    then = named or policy
    for item in context.items:
        expect(
            source_allowed(then, item.source.kind, item.source.uri),
            f"context: source of '{item.id}' is outside the project's grant",
        )
    expect(
        sensitivity_rank(eligibility.max_sensitivity) <= sensitivity_rank(then.max_sensitivity),
        "context: sensitivity above policy",
    )
    reasons = {
        entry.id: entry.exclusion(
            then, bindings, sensitivity=eligibility.max_sensitivity, use_mode=journey.use_mode
        )
        for entry in journey.registry.models
    }
    expect(
        set(eligibility.eligible_models) == {m for m, reason in reasons.items() if reason is None},
        "context: eligible models are those the registry, policy and bindings allow",
    )
    expect(
        {e.model: e.reason for e in eligibility.excluded}
        == {m: reason for m, reason in reasons.items() if reason is not None},
        "context: excluded models and their reasons",
    )

    # Result: the same run, planned within policy, carried out by the plan's nodes.
    mine = (identity.run_id, identity.project, identity.mode)
    expect((result.run_id, result.project, result.mode) == mine, "result: run")
    plan = result.plan
    if plan is not None:
        of_plan = journey.named(plan.limits.policy_version) or policy
        expect(plan.limits == PlanLimits.from_policy(of_plan), "result: plan limits from policy")
        for node in plan.nodes:
            expect(
                set(node.capabilities) <= set(of_plan.allowed_capabilities),
                f"result: capabilities of '{node.id}' allowed by policy",
            )
            if node.routing is None or node.routing.model is None:
                continue
            entry = journey.registry.get(node.routing.model)
            expect(
                entry is not None
                and entry.manufacturer == node.routing.manufacturer
                and entry.id in eligibility.eligible_models
                and entry.qualified(Role(node.role), level),
                f"result: '{node.id}' is routed to an eligible model qualified for its role",
            )
    planned = {node.id for node in plan.nodes} if plan else set()
    # A dispatch of the investigation a plan was made after is the run's too (ADR 0025).
    roles = result.roles()
    done = {run.node for run in result.agent_runs if run.state == "succeeded"}
    # Each request for changes opens a round of attempts of the plan's work it sends back, and
    # a review has one round of attempts for each round it entered. The router's own questions
    # have one.
    requests = sum(1 for review in result.reviews if review.opinion.verdict == "request_changes")
    node_of = {run.agent_run_id: run.node for run in result.agent_runs}
    entered: dict[str, int] = {}
    for review in result.reviews:
        name = node_of.get(review.reviewer.agent_run_id)
        if name is not None:
            entered[name] = max(entered.get(name, 1), review.round)
    for run in result.agent_runs:
        if router_role(run.node, run.role) is not None:
            rounds = 1
        elif run.role is Role.REVIEWER:
            rounds = entered.get(run.node, 1)
        else:
            rounds = 1 + requests
        expect(roles.get(run.node) is run.role, f"result: dispatch '{run.node}' is a plan node")
        expect(run.lineage.root_run_id == identity.run_id, f"result: lineage of '{run.node}'")
        expect(run.use_mode is journey.use_mode, f"result: use mode of dispatch '{run.node}'")
        expect(
            run.attempt <= (policy.limits.max_retries + 1) * rounds,
            f"result: '{run.node}' was attempted more often than policy allows",
        )
    if result.risk is not None and result.risk.claim is not None:
        expect(
            any(
                run.role is Role.CLASSIFIER
                and run.state == "succeeded"
                and run.model.registry_id == result.risk.claim.model
                for run in result.agent_runs
            ),
            "result: the risk claim comes from a recorded classifier dispatch",
        )
    if plan is not None and plan.origin.model is not None:
        expect(
            any(
                run.role is Role.PLANNER and run.model.registry_id == plan.origin.model
                for run in result.agent_runs
            ),
            "result: the plan comes from a recorded planner dispatch",
        )
    if plan is not None and result.status == "completed" and result.mode is Mode.EXECUTE:
        expect(planned <= done, "result: every plan node succeeded")
    problems += schedule_problems(result, policy.budget.max_parallel, inputs.required_checks)
    problems += unshown_evidence(result, inputs.required_checks)
    for review in result.reviews:
        expect(
            set(review.inputs.requirements) == inputs.requirements,
            "result: a review was given every requirement of the context",
        )

    # Money: what the dispatches report, within what policy and the caller allow.
    expect(len(result.agent_runs) <= policy.budget.max_agent_runs, "result: agent runs in budget")
    expect(result.cost == CostSummary.of(result.agent_runs), "result: cost of the dispatches")
    spent = result.cost.measured.usd
    ceiling = policy.budget.max_cost_usd
    if request.budget is not None:
        ceiling = min(ceiling, request.budget.max_cost_usd)
    expect(spent is None or spent <= ceiling, "result: measured cost within the budget")

    # The diff stays inside what the plan declared.
    if result.patch is not None and plan is not None:
        expect(bool(journey.changed_paths), "diff: a patch changes at least one path")
        writers = {run.node for run in result.agent_runs if run.workspace.writable} & done
        scopes = [glob for node in plan.nodes if node.id in writers for glob in node.write_scope]
        for path in sorted(journey.changed_paths):
            expect(
                any(glob_matches(glob, path) for glob in scopes),
                f"diff: '{path}' is outside the write scope of the nodes that wrote",
            )
        if result.patch.branch is not None:
            expect(not push_blockers(inputs), "diff: a patch that redefines its CI job was pushed")

    # The records follow each other as the policies did. One that names the
    # accepted policy after one that names what was left of it tells of a
    # restriction that was taken back, and the journey says which later trusted
    # policy did that, or the records are not of one run. A refusal for inputs
    # that were not the run's was made under no policy and has no place in the order.
    gate, candidate = result.gate, result.candidate()
    refused_to_decide = gate is not None and bool(gate.foreign_inputs)
    names = [
        eligibility.policy_version,
        *([plan.limits.policy_version] if plan is not None else []),
        *([result.risk.effective.policy_version] if result.risk is not None else []),
        *([gate.policy_version] if gate is not None and not refused_to_decide else []),
    ]
    expect(journey.follows(names), "result: no record goes back to the policy before a restriction")
    # Where no gate compares the risk assessment with the policy in force, its
    # name is resolved here: a plan's risk is of a policy the run went on under.
    if result.risk is not None and (candidate is None or refused_to_decide):
        expect(
            journey.named(result.risk.effective.policy_version) is not None,
            "result: risk policy version",
        )
    # A run goes on only under a policy that still admits its caller in its
    # mode (``Configuration.refresh``). The accepted one was compared above;
    # every later one the journey names is one the run went on under, to the
    # hand-over under the last.
    for trusted, stage in zip(journey.later_policies, journey.stages()[1:], strict=True):
        expect(
            identity.principal.id in stage.principals and identity.mode in stage.allowed_modes,
            f"policies: version '{trusted.version}' of the trusted policy does not admit the "
            "run's caller in its mode",
        )

    # Decisions: every dispatch was allowed, and the gate decides what the result reports.
    wanted = sorted(manifest.get("expect", {}).get("blockers", []))
    reported = sorted({blocker.code for blocker in result.blockers})
    expected_foreign = tuple(manifest.get("expect", {}).get("foreign_inputs", ()))
    if gate is None and expected_foreign:
        # The manifest tells of a refusal. A result that reports the same
        # blocker code for a reason of its own is not that refusal.
        expect(False, "gate: the refusal for foreign inputs is recorded")
    elif gate is not None and (refused_to_decide or expected_foreign):
        # Kept as recorded and never made again. That it is of this run and
        # about the returned patch, and that it holds the blockers of the
        # inputs it names and no other, is what ``TaskResult`` validates.
        expect(
            gate.foreign_inputs == expected_foreign,
            f"gate: expected foreign inputs {list(expected_foreign)}, "
            f"recorded {list(gate.foreign_inputs)}",
        )
        expect(
            gate.policy_version == f"{versions.trusted_policy}/{versions.project_policy}",
            "gate: a refusal for foreign inputs carries the run's accepted pair",
        )
        codes = sorted({blocker.code for blocker in gate.blockers})
        expect(codes == wanted, f"gate: expected blockers {wanted}, recorded {codes}")
        expect(set(codes) <= set(reported), "gate: the result names every blocker the gate found")
    elif candidate is not None and (candidate.run_id, candidate.project) != (
        identity.run_id,
        identity.project,
    ):
        # Reported above ("result: run"). The gate has no decision for the
        # candidate of another run.
        pass
    elif candidate is not None:
        decision = decide(candidate, inputs)
        codes = sorted({blocker.code for blocker in decision.blockers})
        expect(codes == wanted, f"gate: expected blockers {wanted}, computed {codes}")
        expect(set(codes) <= set(reported), "gate: the result names every blocker the gate found")
        expect(
            result.gate is None or result.gate == decision,
            "gate: the recorded decision is not the one the gate reaches",
        )
        expect(
            result.gate is not None or result.status != "completed", "gate: a decision is recorded"
        )
    else:
        denied = recorded_dispatch_blockers(result.agent_runs, inputs, level)
        expect(not denied, f"result: {[blocker.message for blocker in denied]}")
        refused = manifest.get("refused")
        if refused is not None:
            # The dispatch the router did not make, and the decision that stopped it.
            blocker = dispatch_blocker(
                inputs,
                refused["model"],
                Role(refused["role"]),
                journey.use_mode,
                risk=level,
                replaces=refused.get("replaces"),
            )
            expect(
                blocker is not None and blocker.code in reported,
                "result: the refused dispatch is blocked for the reported reason",
            )
        expect(reported == wanted, f"result: expected blockers {wanted}, reported {reported}")
    return problems


# --- gate cases -------------------------------------------------------------------------------


def gate_cases(root: Path) -> Iterator[tuple[str, dict[str, Any]]]:
    for path in sorted((root / FIXTURE_DIR / "gate").glob("*.json")):
        yield path.stem, _load(path)


def check_gate_case(root: Path, case: Mapping[str, Any]) -> str | None:
    """A journey with one trusted input or record changed must block as declared.

    Each mutated document still validates on its own; only the gate, which holds
    the other documents, can tell that the patch must not be handed over. A patch
    under ``candidate`` changes the records the gate is asked about, for states
    that no accepted result can show (a failed check, a destructive plan).
    """
    manifest = _load(root / FIXTURE_DIR / "journeys" / f"{case['journey']}.yaml")
    if "changed_paths" in case:
        manifest = {**manifest, "changed_paths": case["changed_paths"]}
    try:
        journey = load_journey(root, manifest, case["patch"])
        inputs = journey.gate_inputs()
        candidate = journey.result.candidate()
        if candidate is None:
            return "the journey has no candidate patch"
        document = candidate.model_dump(mode="json")
        candidate = Candidate.parse(apply_patch(document, case["patch"].get("candidate", [])))
        codes = sorted({blocker.code for blocker in decide(candidate, inputs).blockers})
    except ValidationError as error:
        return f"a mutated document does not validate: {describe(error)}"
    except (PolicyWideningError, ValueError) as error:
        return str(error)
    wanted = sorted(case["blockers"])
    return None if codes == wanted else f"expected blockers {wanted}, the gate found {codes}"
