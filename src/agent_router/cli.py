"""Small troubleshooting CLI: the contract harness, the configuration of an installation
and what its runs have used."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shlex
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import yaml
from pydantic import ValidationError

from . import __version__, serving
from .budget.account import BudgetError
from .budget.service import Budgets
from .budget.store import USAGE_FILE, Scope, SqliteUsageStore, UsageStoreError
from .config import (
    ConfigError,
    ConfigStore,
    Configuration,
    CredentialError,
    Refused,
    RunConfiguration,
    Secret,
    installed_directory,
    readiness_problems,
    resolve_credential,
)
from .config.credentials import GIVEN_AWAY, UNUSED, vault_held_back
from .contracts import CONTRACTS, Mode, Principal, Sensitivity, UseMode, harness
from .contracts.api import ErrorCode
from .contracts.base import Contract
from .evaluation import commands as evaluation
from .interface import Refused as Refused_
from .interface import Unanswered as Unanswered_
from .interface import Unsent as Unsent_
from .interface import refusal
from .interface.wire import directory as installation
from .interface.wire import supervisor
from .rollout import simulate
from .telemetry import by_model, by_task_class, render, ticket_summary

if TYPE_CHECKING:
    from .contracts.project import EndpointBinding
    from .tools.conformance import Report


def _contracts_export(args: argparse.Namespace) -> int:
    root = Path(args.root)
    if args.check:
        drift = harness.schema_drift(root)
        for name in drift:
            print(f"schema out of date: {harness.SCHEMA_DIR}/{name}", file=sys.stderr)
        return 1 if drift else 0
    for path in harness.write_schemas(root):
        print(path.relative_to(root))
    return 0


def _contracts_validate(args: argparse.Namespace) -> int:
    path = Path(args.file)
    try:
        text = sys.stdin.read() if args.file == "-" else path.read_text(encoding="utf-8")
        document = yaml.safe_load(text) if path.suffix in (".yaml", ".yml") else json.loads(text)
    except (OSError, UnicodeDecodeError) as error:
        print(f"cannot read {args.file}: {type(error).__name__}", file=sys.stderr)
        return 2
    except (yaml.YAMLError, ValueError) as error:
        # JSON errors are ValueErrors, and so is what the YAML loader raises for a
        # scalar such as 2026-02-30. The message can quote the document; say only
        # where the parser stopped.
        mark = getattr(error, "problem_mark", None)
        line = getattr(error, "lineno", None) or (mark.line + 1 if mark else "?")
        print(f"{args.file} is not well-formed (line {line})", file=sys.stderr)
        return 2
    try:
        CONTRACTS[args.contract].parse(document)
    except ValidationError as error:
        # Never echo the rejected values: a document can be invalid because it holds a secret.
        print(f"invalid {args.contract}: {harness.describe(error)}", file=sys.stderr)
        return 1
    print(f"valid {args.contract}")
    return 0


def _contracts_check(args: argparse.Namespace) -> int:
    root = Path(args.root)
    problems: list[str] = []
    count = 0
    for fixture in harness.fixtures(root):
        count += 1
        problem = harness.check_fixture(fixture)
        if problem:
            problems.append(f"{fixture.id}: {problem}")
    world = harness.load_world(root)
    for name, scenario in harness.scenarios(root):
        count += 1
        problems += [f"scenario {name}: {p}" for p in harness.run_scenario(scenario, world)]
    for name, manifest in harness.journeys(root):
        count += 1
        problems += [f"journey {name}: {p}" for p in harness.check_journey(root, manifest)]
    for name, case in harness.gate_cases(root):
        count += 1
        problem = harness.check_gate_case(root, case)
        if problem:
            problems.append(f"gate {name}: {problem}")
    for name, timeline in simulate.timelines(root):
        count += 1
        problems += [f"rollout {name}: {p}" for p in simulate.replay(root, timeline)]
    problems += [f"schema out of date: {name}" for name in harness.schema_drift(root)]
    for problem in problems:
        print(f"FAIL {problem}", file=sys.stderr)
    print(f"{count} fixtures, scenarios and journeys checked, {len(problems)} problem(s)")
    return 1 if problems else 0


def _config_dir(args: argparse.Namespace) -> Path:
    return installed_directory(args.dir)


def _open(args: argparse.Namespace) -> ConfigStore | None:
    """The configuration as a router would load it, without recording anything."""
    try:
        return ConfigStore(_config_dir(args), preview=True)
    except ConfigError as error:
        for problem in error.problems:
            print(f"FAIL {problem}", file=sys.stderr)
        print(f"configuration refused, {len(error.problems)} problem(s)")
        return None


def _config_check(args: argparse.Namespace) -> int:
    store = _open(args)
    if store is None:
        return 1
    snapshot = store.current
    print(f"registry        version {snapshot.registry.version}")
    print(f"trusted policy  version {snapshot.trusted.version}  tenant {snapshot.trusted.tenant}")
    unusable = snapshot.unusable()
    for entry in snapshot.registry.models:
        modes = ",".join(
            terms.mode.value for terms in entry.use_modes if terms.status == "verified"
        )
        if not entry.enabled:
            state = "disabled"
        elif entry.id in unusable:
            state = f"not usable here ({unusable[entry.id]})"
        else:
            state = "usable"
        print(
            f"  {entry.id:<24} {entry.manufacturer}/{entry.provider:<12} "
            f"{entry.runtime_adapter:<18} {entry.auth.mode:<20} {modes or '-':<32} {state}"
        )
    problems = readiness_problems(snapshot) if args.readiness else []
    for problem in problems:
        print(f"FAIL {problem}", file=sys.stderr)
    print(f"configuration valid, {len(problems)} readiness problem(s)")
    return 1 if problems else 0


def _runtime_check(args: argparse.Namespace) -> int:
    """Ask each model's client on this machine whether a run of it could start now."""
    import tempfile

    from .runtime import dispatch

    store = _open(args)
    if store is None:
        return 1
    snapshot = store.current
    unusable = snapshot.unusable()
    named = set(args.model or ())
    unknown = named - {entry.id for entry in snapshot.registry.models}
    if unknown:
        print(f"the registry has no model {', '.join(sorted(unknown))}", file=sys.stderr)
        return 2
    checked = ready = 0
    for entry in snapshot.registry.models:
        if named and entry.id not in named:
            continue
        where = f"  {entry.id:<24} {entry.runtime_adapter:<18}"
        if not entry.enabled:
            print(f"{where} disabled")
            continue
        if entry.id in unusable:
            print(f"{where} not usable here ({unusable[entry.id]})")
            continue
        make = dispatch.ADAPTERS.get(entry.runtime_adapter)
        if make is None:
            print(f"{where} not checked: this adapter starts no client")
            continue
        checked += 1
        key = None
        if entry.auth.mode == "api_key":
            # Resolved as a run would resolve it, and not given to the client: the
            # questions of a check ask no model.
            try:
                # A run gives it to the client: a ``vault:`` key is refused unread (ADR 0027).
                key = resolve_credential(entry.auth.credential, to_a_program=True)
            except CredentialError as refused:
                print(f"{where} not ready")
                print(f"FAIL {entry.id}: {refused}", file=sys.stderr)
                continue
        found = dispatch.seat(entry, snapshot.bindings, key)
        if isinstance(found, str):
            print(f"{where} not ready")
            print(f"FAIL {entry.id}: {found}", file=sys.stderr)
            continue
        with tempfile.TemporaryDirectory(prefix="agent-router-check-") as scratch:
            answer = make().ready(found, Path(scratch) / "check")
        print(f"{where} {answer.version or '-':<12} {'ready' if answer.ready else 'not ready'}")
        for problem in answer.problems:
            print(f"FAIL {entry.id}: {problem}", file=sys.stderr)
        for note in answer.notes:
            print(f"     {entry.id}: {note}")
        ready += answer.ready
    print(f"{ready} of {checked} model(s) ready to run here")
    return 0 if ready == checked else 1


def _pinned(args: argparse.Namespace, mode: Mode | None) -> RunConfiguration | int:
    """What a run of a project would be pinned to here. An exit code when it would be refused.

    Without a mode the question is an inspection and starts nothing: it is
    answered in a mode the project allows, planning before execution. A
    project that only executes can be inspected as one that only plans can.
    """
    store = _open(args)
    if store is None:
        return 1
    snapshot = store.current
    people = [i for i in snapshot.bindings.identities if args.principal in (None, i.principal)]
    if len(people) != 1:
        print("name one of the bound principals with --principal", file=sys.stderr)
        return 2
    principal = Principal(id=people[0].principal, tenant=people[0].tenant, auth="local_process")
    try:
        workspace = str(Path(args.workspace).absolute())
    except OSError:
        # The directory this process was started in is gone. The path stays as
        # it was given, and the workspace is refused like any that is not there.
        workspace = args.workspace
    modes = [mode] if mode is not None else list(Mode)
    for at, one in enumerate(modes, 1):
        try:
            return Configuration(store).authorize(
                principal,
                project=args.project,
                mode=one,
                cwd=workspace,
                record=False,
            )
        except Refused as refused:
            if refused.code is ErrorCode.MODE_NOT_ALLOWED and at < len(modes):
                continue
            for problem in refused.problems:
                print(f"FAIL {problem}", file=sys.stderr)
            print(f"refused: {refused.code.value}: {refused}")
            return 1
    return 1


def _inspected(args: argparse.Namespace) -> RunConfiguration | int:
    """A project as an inspection sees it: in the mode that was named, or in one it allows."""
    return _pinned(args, Mode(args.mode) if args.mode else None)


def _config_project(args: argparse.Namespace) -> int:
    run = _pinned(args, Mode(args.mode))
    if isinstance(run, int):
        return run
    versions = run.versions
    print(f"project         {run.accepted.project}" + (" (default)" if run.default else ""))
    kind = "directory snapshot" if run.directory else "commit"
    print(f"workspace       {run.workspace.repository} at {kind} {run.workspace.base_revision}")
    print(
        f"versions        registry {versions.registry}, trusted policy {versions.trusted_policy}, "
        f"project {versions.project_config}, project policy {versions.project_policy}"
    )
    policy = run.policy
    print(f"modes           {', '.join(mode.value for mode in policy.allowed_modes)}")
    print(f"providers       {', '.join(policy.allowed_providers)}")
    print(f"max sensitivity {policy.max_sensitivity.value}")
    eligibility = run.eligibility(Sensitivity(args.sensitivity), UseMode(args.use_mode))
    print(f"models for {args.sensitivity} data, {args.use_mode}:")
    for model in eligibility.eligible_models:
        print(f"  {model:<24} eligible")
    for excluded in eligibility.excluded:
        print(f"  {excluded.model:<24} excluded ({excluded.reason})")
    return 0


# --- tools and gateways -------------------------------------------------------------------------

_PROFILES = ("router", "planner", "reviewer", "worker")


def _variable(text: str) -> str:
    if not text.isascii() or not text.replace("_", "A").isalnum() or text[:1].isdigit():
        raise argparse.ArgumentTypeError("not the name of an environment variable")
    return text


def _tools_checked(args: argparse.Namespace) -> tuple[Report, bool] | int:
    """Ask the bound endpoints what they serve, for a project. The report, and whether all could
    be asked."""
    import anyio

    from .tools import conformance
    from .tools import rules as tool_rules
    from .tools.surface import misbound

    run = _inspected(args)
    if isinstance(run, int):
        return run
    held: dict[str, Secret] = {}
    absent: set[str] = set()
    for binding in run.snapshot.bindings.endpoints:
        # The credential of an endpoint that is not used is not read (a vault value that would
        # be given to another program, a plain connection to another machine): the report
        # says it is not used (``misbound``), as a run finds it.
        if binding.credential is not None and misbound(binding) is None:
            try:
                held[binding.name] = resolve_credential(
                    binding.credential, bindings=run.snapshot.bindings
                )
            except CredentialError as error:
                # Its reference is the operator's own word. Its value is never shown.
                absent.add(binding.name)
                print(
                    f"FAIL endpoint {binding.name}: its credential is not there ({error})",
                    file=sys.stderr,
                )
    in_force = tool_rules.in_force(run.snapshot.trusted)

    def secret(binding: EndpointBinding) -> Secret | None:
        if binding.name in absent:
            raise CredentialError("the credential is not there")
        return held.get(binding.name)

    async def check() -> Report:
        # Every endpoint is in the report, one without its credential as one
        # that could not be asked: it is not used, and the report says so.
        return await conformance.check(
            run.policy,
            in_force,
            run.snapshot.bindings.endpoints,
            secret,
            lambda: datetime.now(UTC),
            timeout=args.timeout,
        )

    return anyio.run(check), not absent


def _tools_check(args: argparse.Namespace) -> int:
    """Whether the endpoints of this installation are what the policy takes them for.

    0, or 1 when an endpoint is not usable for a profile it is bound for: it
    serves more than the profile may have, answers a caller it should turn
    away, is opened by another endpoint's credential, or could not be asked.
    The decision is the one a call and a client's configuration go by
    (``tools.admission``). A capability that no endpoint serves is said and is
    no failure: a run that needs it is told so before it starts.
    """
    from .tools import conformance

    checked = _tools_checked(args)
    if isinstance(checked, int):
        return checked
    report, whole = checked
    lines = conformance.lines(report)
    for line in lines:
        print(line)
    if not lines:
        print("no endpoint is bound")
    return 0 if whole and report.ok else 1


def _tools_draft(args: argparse.Namespace) -> int:
    """Rules for the reads an endpoint's servers claim, printed for the operator to read.

    0, or 1 when the endpoint is not bound or could not be asked. Nothing is
    written: the rules count once the operator puts them into the trusted
    policy (ADR 0026).
    """
    import anyio

    from .tools import draft as drafting
    from .tools import inventory
    from .tools.endpoint import EndpointError
    from .tools.surface import misbound

    store = _open(args)
    if store is None:
        return 1
    found = [one for one in store.current.bindings.endpoints if one.name == args.endpoint]
    if not found:
        print(f"FAIL no endpoint '{args.endpoint}' is bound", file=sys.stderr)
        return 1
    binding = found[0]
    if vault_held_back(binding):
        print(f"FAIL endpoint {binding.name}: {GIVEN_AWAY}", file=sys.stderr)
        return 1
    wrong = None if binding.credential is None else misbound(binding)
    if wrong is not None:
        print(f"FAIL endpoint {binding.name}: {UNUSED}: {wrong}", file=sys.stderr)
        return 1
    try:
        secret = (
            None
            if binding.credential is None
            else resolve_credential(binding.credential, bindings=store.current.bindings)
        )
    except CredentialError as error:
        print(
            f"FAIL endpoint {binding.name}: its credential is not there ({error})", file=sys.stderr
        )
        return 1

    async def asked() -> inventory.Inventory:
        return await inventory.read(binding, secret, now=datetime.now(UTC), timeout=args.timeout)

    try:
        served = anyio.run(asked)
    except EndpointError as error:
        print(f"FAIL endpoint {binding.name}: {error}", file=sys.stderr)
        return 1
    print(drafting.text(drafting.draft(binding, served, args.capability)), end="")
    return 0


def _tools_list(args: argparse.Namespace) -> int:
    """The tools one profile is given in a project now, by the endpoints that are usable for it."""
    checked = _tools_checked(args)
    if isinstance(checked, int):
        return checked
    report, whole = checked
    seen: set[str] = set()
    for endpoint in report.endpoints:
        verdict = endpoint.verdicts.get(args.profile)
        if verdict is None or not verdict.usable:
            continue
        for tool in verdict.tools:
            if tool.name not in seen:
                seen.add(tool.name)
                print(f"{tool.name:<44} {tool.capability:<20} {tool.effect:<16} {verdict.endpoint}")
    for capability, tools in report.missing.get(args.profile, {}).items():
        print(
            f"missing: capability '{capability}' "
            + (f"({', '.join(tools[:5])})" if tools else "(no rule classifies a tool for it)")
        )
    return 0 if whole and report.ok else 1


def _gateway_fragment(args: argparse.Namespace) -> int:
    from .tools import gateway

    directory = os.path.abspath(args.dir) if args.dir else None
    print(
        "# For the 'mcp-servers' list of your own GridCTL stack: one gateway per person,\n"
        "# bound to this machine and behind gateway.auth. Whoever reaches that gateway\n"
        "# follows the runs of the account it runs under. Check the stack with:\n"
        "#   agent-router gateway check --inbound <stack.yaml>"
    )
    print(yaml.safe_dump([gateway.fragment(directory)], sort_keys=False), end="")
    return 0


def _gateway_stack(args: argparse.Namespace) -> int:
    from .tools import gateway
    from .tools import rules as tool_rules

    run = _inspected(args)
    if isinstance(run, int):
        return run
    profiles = tuple(dict.fromkeys(args.profile))
    stack = gateway.skeleton(
        tool_rules.in_force(run.snapshot.trusted),
        run.policy,
        profiles,
        name=args.name,
        token=args.token_variable,
    )
    print(gateway.rendered(stack, profiles), end="")
    return 0


def _gridctl_says() -> str | None:
    """What the installed gridctl says its version is. ``None``: there is none, or it says none."""
    import shutil
    import subprocess

    program = shutil.which("gridctl")
    if program is None:
        return None
    try:
        done = subprocess.run(
            [program, "version"], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _gateway_check(args: argparse.Namespace) -> int:
    """Whether a stack file can be what it is meant to be. Nothing in the file is printed.

    0, 1 for a problem, 2 when the file cannot be read as a stack. A file
    says what a gateway is meant to serve; ``tools check`` asks the running
    one.
    """
    from .tools import gateway
    from .tools import rules as tool_rules

    try:
        document = yaml.safe_load(Path(args.file).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as error:
        print(f"cannot read {args.file}: {type(error).__name__}", file=sys.stderr)
        return 2
    except (yaml.YAMLError, ValueError):
        # The parser's message can quote the file, and the file can hold a token.
        print(f"{args.file} is not well-formed", file=sys.stderr)
        return 2
    if not isinstance(document, dict):
        print(f"{args.file} is not a stack", file=sys.stderr)
        return 2
    profiles = tuple(dict.fromkeys(args.profile or ()))
    if args.allow_submit and not args.inbound:
        print("--allow-submit is about a person's own stack (--inbound)", file=sys.stderr)
        return 2
    if args.inbound:
        if args.project or profiles:
            print(
                "--inbound is about a person's own stack: no project, no profile", file=sys.stderr
            )
            return 2
        found = gateway.inbound(document, allow_submit=args.allow_submit)
    elif args.project:
        if not profiles:
            print("name the profiles the stack is for with --profile", file=sys.stderr)
            return 2
        run = _inspected(args)
        if isinstance(run, int):
            return run
        found = gateway.role_stack(
            document, tool_rules.in_force(run.snapshot.trusted), run.policy, profiles
        )
    else:
        found = gateway.role_stack(document)
    lines, ok = found.lines(), found.ok
    if args.installed:
        said = _gridctl_says()
        if said is None:
            lines.append("problem: gridctl is not installed here, or does not say its version")
            ok = False
        else:
            # A requirement that is not written as one is a problem of the file, said above.
            here = gateway.installed(said, gateway.required(document)[0])
            lines += here.lines()
            ok = ok and here.ok
    for line in lines:
        print(line)
    problems = sum(1 for line in lines if line.startswith("problem: "))
    print(f"{problems} problem(s)")
    return 0 if ok else 1


def _moment(text: str) -> datetime:
    """A moment given on the command line. Without an offset it is UTC."""
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _usage(
    args: argparse.Namespace,
) -> tuple[SqliteUsageStore | None, Scope, Principal] | None:
    """The usage store of this installation, and whose records this caller reads.

    The commands serve an installation of one person. Whoever can run them as
    the router's user is the principal its bindings name, and reads what the
    operator's trusted policy grants that person: its tenant, and the projects
    it is granted. Neither can be asked for on the command line: ``--project``
    only narrows. Bindings that serve several principals are refused, because
    nothing here can tell which of them is asking; their usage is read through
    the router, which verifies its callers (TCD-70). Removing old records and
    writing amounts off are bound to the same scope.
    ``None`` after a refusal was printed; no store when nothing was recorded yet.
    """
    config = _open(args)
    if config is None:
        return None
    snapshot = config.current
    trusted, bindings = snapshot.trusted, snapshot.bindings
    people = sorted({identity.principal for identity in bindings.identities})
    if len(people) != 1:
        print(
            f"FAIL these bindings serve {len(people)} principals: their usage is read "
            "through the router, which knows who asks",
            file=sys.stderr,
        )
        return None
    # The bindings of an accepted configuration name people of the policy's tenant only.
    caller = Principal(id=people[0], tenant=trusted.tenant, auth="local_process")
    granted = {grant.project for grant in trusted.grants if caller.id in grant.principals}
    wanted = set(args.project or granted)
    if not wanted <= granted:
        print("FAIL a project that is not granted to the caller", file=sys.stderr)
        return None
    scope = Scope(caller.tenant, frozenset(wanted))
    path = Path(bindings.state_dir) / USAGE_FILE
    if not path.exists():
        return None, scope, caller
    try:
        return SqliteUsageStore(path), scope, caller
    except UsageStoreError as error:
        print(f"FAIL {error}", file=sys.stderr)
        return None


def _table(rows: Sequence[Mapping[str, object]], columns: Mapping[str, str]) -> str:
    """Rows as aligned text. ``columns`` maps a key of the rows to its heading."""

    def cell(row: Mapping[str, object], key: str) -> str:
        value: object = row
        for part in key.split("."):
            assert isinstance(value, Mapping)
            value = value[part]
        return "-" if value is None else str(value)

    cells = [list(columns.values())] + [[cell(row, key) for key in columns] for row in rows]
    widths = [max(len(line[at]) for line in cells) for at in range(len(columns))]
    return "\n".join(
        "  ".join(cell.ljust(width) for cell, width in zip(line, widths, strict=True)).rstrip()
        for line in cells
    )


_MONEY = {
    "measured_usd": "measured USD",
    "estimated_usd": "estimated USD",
    "unresolved_usd": "held, unreported USD",
    "subscription_dispatches": "subscription",
}
#: The columns of the tables. ``a.b`` is the value ``b`` of the object ``a`` in a
#: row: the table picks numbers out of the rows, and ``--json`` prints the rows whole.
_BY_MODEL = {
    "model": "model",
    "task_class": "task class",
    "dispatches": "dispatches",
    "succeeded": "ok",
    "failed": "failed",
    "retries": "retries",
    "revisions": "revisions",
    "fallbacks_to": "took over",
    "fallbacks_from": "replaced",
    "rate_limited": "rate limited",
    "dispatches_without_usage": "no usage",
    **_MONEY,
    "runs_written.runs": "runs written",
    "runs_written.accepted": "accepted",
    "runs_written.blocked": "blocked",
    "runs_written.rework": "rework",
    "runs_written.escalations": "escalations",
    "runs_written.findings_blocker": "blocker findings",
    "runs_written.checks_failed": "failed checks",
    "runs_written.human_approval_required": "human approval",
    "runs_written.of_accepted_tasks.measured_usd": "accepted tasks: measured USD",
    "runs_written.of_accepted_tasks.estimated_usd": "accepted tasks: estimated USD",
}
_BY_TASK_CLASS = {
    "task_class": "task class",
    "risk": "risk",
    "runs": "runs",
    "accepted": "accepted",
    "accepted_undelivered": "accepted, not handed over",
    "blocked": "blocked",
    "failed": "failed",
    "cancelled": "cancelled",
    "rework": "rework",
    "escalations": "escalations",
    "findings_blocker": "blocker findings",
    "checks_failed": "failed checks",
    "human_approval_required": "human approval",
    "budget_refusals": "budget refusals",
    **_MONEY,
    "of_accepted_tasks.measured_usd": "accepted tasks: measured USD",
    "of_accepted_tasks.estimated_usd": "accepted tasks: estimated USD",
}


def _usage_metrics(args: argparse.Namespace) -> int:
    opened = _usage(args)
    if opened is None:
        return 1
    store, scope, _ = opened
    try:
        sys.stdout.write(render(store.series(scope)) if store is not None else "")
    except UsageStoreError as error:
        print(f"FAIL {error}", file=sys.stderr)
        return 1
    return 0


def _usage_report(args: argparse.Namespace) -> int:
    opened = _usage(args)
    if opened is None:
        return 1
    store, scope, _ = opened
    try:
        # Whole runs, chosen by when they were accepted. Never a slice of events.
        events = (
            []
            if store is None
            else store.histories(scope, since=args.since, until=args.until, as_of=args.as_of)
        )
    except UsageStoreError as error:
        print(f"FAIL {error}", file=sys.stderr)
        return 1
    rows: list[dict[str, object]]
    if args.by == "model":
        rows = [row.as_dict() for row in by_model(events)]
        columns = _BY_MODEL
    else:
        rows = [row.as_dict() for row in by_task_class(events)]
        columns = _BY_TASK_CLASS
    if args.json:
        print(json.dumps(rows, indent=2))
    elif rows:
        print(_table(rows, columns))
    else:
        print("no usage recorded")
    return 0


def _usage_ticket(args: argparse.Namespace) -> int:
    opened = _usage(args)
    if opened is None:
        return 1
    store, scope, _ = opened
    try:
        events = [] if store is None else store.events(scope)
        summary = ticket_summary(events, args.ticket)
    except UsageStoreError as error:
        print(f"FAIL {error}", file=sys.stderr)
        return 1
    except ValueError as error:
        # The string is not repeated: it is not a key, so it could be anything.
        print(f"FAIL {error}", file=sys.stderr)
        return 1
    print(json.dumps(summary.as_dict(), indent=2) if args.json else summary.text())
    return 0


def _usage_log(args: argparse.Namespace) -> int:
    opened = _usage(args)
    if opened is None:
        return 1
    store, scope, _ = opened
    try:
        events = (
            []
            if store is None
            else store.events(
                scope,
                run_id=args.run_id,
                since=args.since,
                until=args.until,
                occurred=args.time == "occurred",
            )
        )
    except UsageStoreError as error:
        print(f"FAIL {error}", file=sys.stderr)
        return 1
    for event in events:
        print(event.canonical_json())
    return 0


def _usage_write_off(args: argparse.Namespace) -> int:
    opened = _usage(args)
    if opened is None:
        return 1
    store, scope, caller = opened
    now = datetime.now(UTC)
    before = now - timedelta(days=args.older_than_days)
    try:
        closed = (
            []
            if store is None
            else Budgets(store, lambda: datetime.now(UTC)).close_out(scope, before, caller, now)
        )
    except (UsageStoreError, BudgetError) as error:
        print(f"FAIL {error}", file=sys.stderr)
        return 1
    runs = len({run_id for run_id, _ in closed})
    print(
        f"wrote off {len(closed)} open amount(s) of {runs} run(s) "
        f"that ended before {before:%Y-%m-%d}"
    )
    return 0


def _usage_prune(args: argparse.Namespace) -> int:
    opened = _usage(args)
    if opened is None:
        return 1
    store, scope, _ = opened
    before = datetime.now(UTC) - timedelta(days=args.older_than_days)
    try:
        pruned = None if store is None else store.prune(scope, before)
    except UsageStoreError as error:
        print(f"FAIL {error}", file=sys.stderr)
        return 1
    events, runs = (0, 0) if pruned is None else (pruned.events, pruned.runs)
    print(f"removed {events} event(s) of {runs} run(s) that ended before {before:%Y-%m-%d}")
    if pruned is not None and pruned.kept_open:
        print(
            f"kept {len(pruned.kept_open)} ended run(s) with an amount still open "
            "(a held amount without a charge, or an estimate): record the charge, "
            "or close them with 'agent-router usage write-off'"
        )
    return 0


def _shown(operation: Callable[[], Contract]) -> int:
    """Print what an operation of the task interface answered, or the blocker it raised."""
    try:
        answer = operation()
    except Unanswered_:
        raise
    except Refused_ as refused:
        print(json.dumps(refused.error.model_dump(mode="json"), indent=2), file=sys.stderr)
        return 1
    print(json.dumps(answer.model_dump(mode="json"), indent=2))
    return 0


#: How long the command waits for a run of the hook that holds the note of its
#: request. Longer than a hook runs.
_NOTE_WAIT = 15.0


def _task_submit(args: argparse.Namespace) -> int:
    """Submit what a person would type in a session, from a shell. The same matcher decides.

    With ``--key`` the request is one that may have been asked before, by the
    hook or by this command, and it is handled as the hook handles a prompt
    delivered again (``client.notes``): the note of the key is taken first,
    the request goes where the note says it went, whatever ``--dir`` names,
    and to the router the note names and no other. Where it goes is written
    into the note before it is sent. A note that cannot be consulted stops
    the command: it does not send a request to a router it has to guess. So
    does a note of another request: a key is one request's, and a task that
    differs from the one the key was used for is not sent under it.

    A command that names a router (``--router``) is sent to that one or to
    none. Where the note says that this same request went to another router,
    nothing is sent, and what the note knows is still said: the run that
    router gave it, and the command that shows that run where it is.

    That the request went elsewhere than ``--dir`` names is said once the
    outcome is known, and not beside a router's refusal: what a router
    refuses is printed as the one JSON document it is.
    """
    from .client import notes, routing
    from .client.activation import DEFAULT_CONVENTION, Activation, match, usage

    found = match(" ".join(args.command_text))
    if not isinstance(found, Activation):
        told = (
            usage(found)
            if found is not None
            else "agent-router: nothing was routed. The text does not begin with the command "
            f"({', '.join(phrase.text for phrase in DEFAULT_CONVENTION.phrases)})."
        )
        print(told, file=sys.stderr)
        return 2

    try:
        asked = routing.request(
            found,
            cwd=os.path.abspath(args.cwd),
            client=args.client,
            key=args.key or routing.key_for("cli", {}),
            # A native client's version is not the router's: a recovery does not know it.
            version=__version__ if args.client == "cli" else "unknown",
        )
    except Refused_ as refused:
        print(json.dumps(refused.error.model_dump(mode="json"), indent=2), file=sys.stderr)
        return 1
    # One installation and, once it greeted, one router: what is printed
    # afterwards names both, whatever shell it is pasted into.
    where = installation(args.dir)
    router: str | None = args.router
    #: Said when the outcome is known: the request went elsewhere than was named.
    elsewhere: str | None = None
    note = notes.Note(args.key) if args.key else None
    if note is not None:
        until = time.monotonic() + _NOTE_WAIT
        try:
            note.take(lambda: until - time.monotonic(), 0.0)
        except notes.Busy:
            print(
                "agent-router: nothing was sent. A run of the hook holds its note of this "
                "request and has not let go of it. Its answer is the one to go by. If it "
                "gave none, run this command again.",
                file=sys.stderr,
            )
            return 1
        except OSError as error:
            print(
                "agent-router: nothing was sent. The note of this request cannot be read "
                f"({error.strerror or 'error'}: {note.path}), and without it this command "
                "does not know whether the request went to a router before, or to which one. "
                "Run it again when the note can be read.",
                file=sys.stderr,
            )
            return 1
        if note.says is not None:
            if note.of != asked.fingerprint():
                # What a router answers to a key that is another request's, said
                # here: sent, this one would go where that one went, and be
                # started there if that one never arrived.
                note.close()
                became = f" and is run {note.run}" if note.run else ""
                conflict = refusal(
                    ErrorCode.IDEMPOTENCY_CONFLICT,
                    "nothing was sent: this key was used before for another request, which "
                    f"went to the router of {note.says.installation}{became}. The same "
                    "command with the same key asks for that request again; a task that "
                    "differs from it needs a key of its own (leave --key out and one is made)",
                    run_id=note.run,
                )
                print(json.dumps(conflict.error.model_dump(mode="json"), indent=2), file=sys.stderr)
                return 1
            said = note.says
            if router is not None and said.router is not None and router != said.router:
                note.close()
                told = (
                    f"agent-router: nothing was sent. This request went to router {said.router} "
                    f"of {said.installation} before, and the command names router {router}."
                )
                if said.run is not None:
                    # The note is of this very request, and that router answered it.
                    told += (
                        f"\nIt is run {said.run} there: that router's receipt for this same "
                        "request. Follow it with: "
                        + routing.command_line(said.installation, "status", said.run)
                    )
                print(told, file=sys.stderr)
                return 2
            if note.says.installation != where:
                elsewhere = (
                    f"note: this request went to the router of {note.says.installation} before. "
                    f"It was asked there, and not at {where}."
                )
            where, router = note.says.installation, note.router or router

    def greeted(name: str) -> None:
        # Before the first byte is sent: where the request goes, as a hook notes it.
        assert note is not None
        note.write(where, name, asked.fingerprint())

    tasks = supervisor(where, router=router, greeted=greeted if note is not None else None)
    nobody: list[bool] = []

    def submit() -> Contract:
        try:
            answer = tasks.submit(asked)
        except Unsent_:
            nobody.append(True)
            raise
        if note is not None:
            before = note.run
            try:
                kept = note.settle(where, answer.run_id, tasks.router, asked.fingerprint())
            except OSError:
                kept = False
            if not kept:
                print(
                    "note: the note of this request was left as it was"
                    + (f" (it names run {before})" if before else "")
                    + ". The hook asked again finds this run by the key.",
                    file=sys.stderr,
                )
        return answer

    try:
        code = _shown(submit)
        if elsewhere is not None and (not code or nobody):
            print(elsewhere, file=sys.stderr)
        if code and note is not None:
            if note.run is not None and nobody:
                # No router said anything. What the note has is worth saying.
                print(
                    f"note: an earlier answer for this request named run {note.run}. Follow it "
                    f"with: {routing.command_line(where, 'status', note.run)}",
                    file=sys.stderr,
                )
            # Refused, or sent to nobody: a note this command made is not
            # kept. One that an earlier asking wrote in stays (``Note.drop``).
            with contextlib.suppress(OSError):
                note.drop()
        return code
    except Unanswered_ as unanswered:
        # The router may have the request. The key is what finds it again, and
        # without --key it was made up here: it is said before it is lost.
        print(json.dumps(unanswered.error.model_dump(mode="json"), indent=2), file=sys.stderr)
        if elsewhere is not None:
            print(elsewhere, file=sys.stderr)
        again = routing.replay(asked, where, tasks.router)
        print(f"{routing.UNKNOWN}\n  {again}", file=sys.stderr)
        return 1
    finally:
        if note is not None:
            note.close()


def _asked(operation: Callable[[], Contract]) -> int:
    """An operation that names its run: asking again is the same command."""
    try:
        return _shown(operation)
    except Unanswered_ as unanswered:
        print(json.dumps(unanswered.error.model_dump(mode="json"), indent=2), file=sys.stderr)
        return 1


def _task_status(args: argparse.Namespace) -> int:
    return _asked(lambda: supervisor(args.dir).status(args.run_id))


def _task_result(args: argparse.Namespace) -> int:
    return _asked(lambda: supervisor(args.dir).result(args.run_id))


def _task_cancel(args: argparse.Namespace) -> int:
    return _asked(lambda: supervisor(args.dir).cancel(args.run_id, args.reason))


def _supervise(args: argparse.Namespace) -> int:
    import logging

    from .ledger.supervise import Supervisor

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    return Supervisor(_config_dir(args), idle=args.idle).run()


def _mcp_serve(args: argparse.Namespace) -> int:
    # Loaded here: no other command needs the MCP library.
    from .interface.server import serve

    serve(lambda: supervisor(args.dir), submit=args.submit)
    return 0


_STATES = {
    "absent": "not there",
    "installed": "installed",
    "outdated": "installed by an earlier version or with other options; install updates it",
    "drifted": "changed since it was installed; left alone without --force",
    "foreign": "there, and not written by this command; left alone without --force",
    "missing": "was installed and is gone; install writes it again",
}
#: The states in which a file this command wrote is not what it would write now.
_STALE = ("outdated", "drifted", "missing")


def _client_bundle(args: argparse.Namespace) -> int:
    from .client import install as entries

    to = Path(args.project) / args.to
    left: list[Path] = []
    try:
        done = entries.place(to, replace=args.replace, within=Path(args.project), left=left)
    except entries.InstallError as error:
        print(f"FAIL {error}", file=sys.stderr)
        return 1
    version = entries.bundle_version()
    words = {"written": "written", "same": "already there", "replaced": "replaced"}
    print(f"{entries.BUNDLE} {version} {to}: {words[done]}")
    for path in left:
        # The bundle is in its place. This is only what is still lying beside it.
        print(
            f"note: {path} is a copy an earlier replacement left, and it could not be "
            "deleted. Nothing uses it; delete it when you can.",
            file=sys.stderr,
        )
    return 0


def _client_overhead(args: argparse.Namespace) -> int:
    # Loaded here: the estimate reads the tools as the MCP library describes them.
    from .client import overhead

    print(json.dumps(overhead.estimate(submit=args.submit), indent=2))
    return 0


def _client_status(args: argparse.Namespace) -> int:
    """What is set up for each client.

    0, 1 when a file cannot be read (an entry's, or one a hook may be in: the
    file is named, the others are still read, and no hook is then called not
    set up), 2 when something is stale or does not fit:
    a file this command wrote that it would write differently now, an entry
    its client refuses, a hook that cannot run as it is written, a hook and an
    entry that ask at two places as their client starts them, or a hook
    beside an entry that also offers task_submit. An entry its client does
    not start (disabled, or one another file's entry stands in for) is listed
    and counts for none of that.

    Every file is listed for whose it is. What is compared with the hook is
    the server the client makes of the files together (``install.as_read``).
    """
    from .client import install as entries

    project = Path(args.project)
    wanted = entries.entry(config_dir=args.dir, submit=args.submit)
    ships = entries.bundle_version()
    failed = stale = False
    for client in tuple(args.client or entries.CLIENTS):
        #: Where the front ends of this client's entries ask: the socket, and
        #: for a person the installation and the home an entry sets for itself.
        asked: dict[Path, tuple[Path, Path, str | None]] = {}
        by_tool = False
        listed = []
        #: Files that were said to be unreadable already, as an entry's.
        named: set[str] = set()
        for target in entries.targets(project, (client,)):
            try:
                listed.append((target, entries.state(target, wanted), entries.present(target)))
            except entries.InstallError as error:
                failed = True
                named.add(os.path.realpath(target.path))
                print(f"FAIL {error}", file=sys.stderr)
        read = entries.as_read(project, client, {target: found for target, _, found in listed})
        for target, now, _ in listed:
            where = "project" if target.ours else "user"
            more = ""
            if target in read:
                # What is judged is the server the client makes here. A file
                # whose entry another file's stands in for is only listed: a
                # part of it that the client never reads alone is no fault.
                started = read[target].entry
                refused = entries.unusable(started, client) if read[target].counts else None
                ended = entries.misstarted(started) if read[target].counts else None
                if not read[target].counts:
                    pass
                elif refused is not None:
                    # Whoever wrote it: a client that refuses the entry starts no server.
                    stale = True
                    more = f"; NOT USABLE ({refused}): {entries.refusal(refused, client)}"
                elif ended is not None:
                    # The client takes the entry, and the program it starts ends at once.
                    stale = True
                    more = f"; NOT USABLE ({ended})"
                elif entries.disabled(started, client):
                    more = f"; disabled: {client} does not start it"
                elif entries.remote(started, client):
                    more = (
                        f"; a server at an address, which {client} connects to and does not "
                        "start: it is not compared with the hook"
                    )
                else:
                    # Where the front end of this entry asks, started by this
                    # client from the environment this command runs in.
                    own = started.get("env")
                    home = own.get("HOME") if isinstance(own, dict) else None
                    socket = entries.listens(started, client)
                    asked[entries.at(socket)] = (
                        socket,
                        entries.reaches(started, client),
                        home if isinstance(home, str) else None,
                    )
                    by_tool = by_tool or entries.offers_submit(started)
                if read[target].note is not None:
                    more += f"; {read[target].note}"
            stale = stale or (target.ours and now in _STALE)
            print(f"{client:<12} {where:<8} {target.path}: {_STATES[now]}{more}")
            if not target.ours and now == "absent":
                print(f"{'':<21} to add it there: {target.native(wanted)}")
        unread: list[Path] = []
        hooks = entries.hooks(project, client, unread)
        for path in unread:
            failed = True
            if os.path.realpath(path) not in named:
                print(
                    f"FAIL {path} cannot be read: whether {client} runs the hook from it is "
                    "not known here",
                    file=sys.stderr,
                )
        for hook in hooks:
            notes = []
            if hook.problem is not None:
                stale = True
                notes.append(
                    f"NOT USABLE ({hook.problem}): it fails for every prompt, and the client "
                    "then lets the prompt through"
                )
            elif hook.client != client:
                stale = True
                notes.append(f"runs for {hook.client or 'no client'}, not for {client}")
            here = hook.listens()
            elsewhere = [
                about for place, about in sorted(asked.items()) if place != entries.at(here)
            ]
            others = sorted({str(to) for _, to, _ in elsewhere if to != hook.reaches()})
            if hook.problem is None and others:
                stale = True
                why = (
                    f" ({client} does not hand {entries.SELECTS} on to an MCP entry that "
                    "does not ask for it: `agent-router client install` writes an entry that "
                    "does (env_vars), or name the directory with --dir)"
                    if client == "codex" and hook.config_dir is None
                    else ""
                )
                notes.append(
                    f"hands tasks to {hook.reaches()}, and the MCP entry follows runs of "
                    f"{', '.join(others)}: a run started here could not be followed{why}"
                )
            for socket, to, home in elsewhere:
                if hook.problem is None and to == hook.reaches():
                    # One installation and two places: the socket is looked
                    # for below the home directory, and the entry has its own.
                    stale = True
                    notes.append(
                        f"hands tasks to {to} at {here}, and the MCP entry, started with "
                        f"HOME={shlex.quote(home or '')}, asks for the same installation at "
                        f"{socket}, where no supervisor of this user listens: a run started "
                        "here could not be followed. Take HOME out of the entry's env"
                    )
            if hook.problem is None and by_tool:
                stale = True
                notes.append(
                    "the MCP entry also offers task_submit (--submit), which is for a client "
                    "without this hook: a prompt whose hook answer was lost could be handed "
                    "over a second time"
                )
            if hook.bundle_version != ships:
                notes.append(
                    f"bundle {hook.bundle_version or 'of no stated version'}; "
                    f"this router comes with {ships}"
                )
            print(f"{client:<12} {'hook':<8} {hook.path}" + "".join(f"; {note}" for note in notes))
        if not hooks and unread:
            # No hook was found, and that is not the same as none being there.
            print(
                f"{client:<12} {'hook':<8} not known: {len(unread)} file(s) one may be in "
                "could not be read"
            )
        elif not hooks:
            print(
                f"{client:<12} {'hook':<8} not set up: a prompt that begins with the command "
                "is not handed to the router here (docs/clients.md)"
            )
        commands = entries.commands(project, client)
        for path in commands:
            print(f"{client:<12} {'command':<8} {path}")
        if not commands:
            print(f"{client:<12} {'command':<8} not generated")
    return 1 if failed else 2 if stale else 0


def _client(args: argparse.Namespace) -> int:
    from .client import install as entries

    wanted = entries.entry(config_dir=args.dir, submit=getattr(args, "submit", False))
    failed = False
    listed = entries.targets(Path(args.project), tuple(args.client or entries.CLIENTS))
    for target in listed:
        if not target.ours:
            if not any(other.ours and other.client == target.client for other in listed):
                # This project's file is the client's own: a home directory as a project.
                failed = True
                own = target.native(wanted) if args.action == "install" else target.native_removal()
                print(
                    f"FAIL {target.path} is where this project's entry would go, and it is "
                    f"written by its client. Use the client's own command: {own}",
                    file=sys.stderr,
                )
            continue
        try:
            if args.action == "install":
                was = entries.install(target, wanted, force=args.force)
                done = "already installed" if was == "installed" else "installed"
            else:
                was = entries.remove(target, force=args.force)
                done = "not there" if was in ("absent", "missing") else "removed"
            print(f"{target.client:<12} {target.path}: {done}")
        except entries.InstallError as error:
            failed = True
            print(f"FAIL {error}", file=sys.stderr)
    return 1 if failed else 0


def build_parser() -> argparse.ArgumentParser:
    # Every option by its whole name, in every command (``serving``).
    parser: argparse.ArgumentParser = serving.Parser(prog="agent-router", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    contracts = commands.add_parser("contracts", help="schemas, fixtures and scenarios")
    actions = contracts.add_subparsers(dest="action", required=True)

    export = actions.add_parser("export", help="write the JSON Schemas")
    export.add_argument("--root", default=".", help="repository root")
    export.add_argument("--check", action="store_true", help="fail when schemas are out of date")
    export.set_defaults(run=_contracts_export)

    validate = actions.add_parser("validate", help="validate one document")
    validate.add_argument("contract", choices=sorted(CONTRACTS))
    validate.add_argument("file", help="JSON or YAML file, or - for JSON on stdin")
    validate.set_defaults(run=_contracts_validate)

    check = actions.add_parser("check", help="run every fixture, scenario and journey")
    check.add_argument("--root", default=".", help="repository root")
    check.set_defaults(run=_contracts_check)

    config = commands.add_parser("config", help="the configuration of this installation")
    actions = config.add_subparsers(dest="action", required=True)
    directory = (
        "configuration directory (default: $AGENT_ROUTER_CONFIG_DIR or ~/.config/agent-router)"
    )

    checked = actions.add_parser("check", help="load the configuration as the router would")
    checked.add_argument("--dir", help=directory)
    checked.add_argument(
        "--readiness",
        action="store_true",
        help="also check what the machine must provide: credentials and login homes",
    )
    checked.set_defaults(run=_config_check)

    project = actions.add_parser("project", help="what a run in a workspace would be pinned to")
    project.add_argument(
        "project",
        nargs="?",
        help="project to select (default: the one a binding of the workspace names, or the "
        "trusted policy's default_project)",
    )
    project.add_argument("--dir", help=directory)
    project.add_argument(
        "--workspace", default=".", help="directory inside the repository, or a directory"
    )
    project.add_argument("--principal", help="bound principal, when the bindings name several")
    project.add_argument("--mode", choices=[mode.value for mode in Mode], default="plan")
    project.add_argument(
        "--sensitivity", choices=[s.value for s in Sensitivity], default="internal"
    )
    project.add_argument(
        "--use-mode", choices=[m.value for m in UseMode], default="personal_interactive"
    )
    project.set_defaults(run=_config_project)

    task = commands.add_parser("task", help="the task interface, from a shell")
    actions = task.add_subparsers(dest="action", required=True)
    submit = actions.add_parser(
        "submit",
        help="hand a command to the router as a session's hook would",
        description="The text is what a person types in a session: "
        "autoroute [plan] [--budget USD] <JIRA-KEY | task>. Put it after '--'.",
    )
    submit.add_argument("command_text", nargs="+", metavar="TEXT", help="the command, as typed")
    submit.add_argument("--dir", help=directory)
    submit.add_argument("--cwd", default=".", help="the directory the task is about")
    submit.add_argument("--key", help="idempotency key; the same key is the same run")
    submit.add_argument(
        "--client",
        choices=["claude-code", "codex", "cli", "other"],
        default="cli",
        help="the client the task came from, as a printed command names it; its "
        "manufacturer's models are preferred (default: cli, none)",
    )
    submit.add_argument(
        "--router",
        help="the router the request was first sent to, as a printed command names it; "
        "another router at this place is not asked",
    )
    submit.set_defaults(run=_task_submit)
    for name, text, run in (
        ("status", "where a run is", _task_status),
        ("result", "what an ended run produced", _task_result),
        ("cancel", "ask a run to stop", _task_cancel),
    ):
        command = actions.add_parser(name, help=text)
        command.add_argument("run_id", help="the run, as submit named it")
        command.add_argument("--dir", help=directory)
        if name == "cancel":
            command.add_argument("--reason", help="a note for whoever serves the interface")
        command.set_defaults(run=run)

    supervise = commands.add_parser(
        "supervise",
        help="keep and carry out the runs of an installation (front ends start it on demand)",
    )
    supervise.add_argument("--dir", help=directory)
    supervise.add_argument(
        "--idle", type=float, default=900.0, help="seconds with nothing to do before it ends"
    )
    supervise.set_defaults(run=_supervise)

    mcp = commands.add_parser("mcp", help="the task interface as an MCP server")
    actions = mcp.add_subparsers(dest="action", required=True)
    serve = actions.add_parser("serve", help="serve standard input and output")
    serving.options(serve, directory)
    serve.set_defaults(run=_mcp_serve)

    client = commands.add_parser(
        "client", help="what Claude Code and Codex need to hand a task over and follow it"
    )
    actions = client.add_subparsers(dest="action", required=True)
    for name, text in (
        ("status", "what is set up: the MCP entry, the hook and the command of each client"),
        ("install", "write the MCP entry into the project's .mcp.json and .codex/config.toml"),
        ("remove", "take the MCP entry out of the project's files"),
    ):
        command = actions.add_parser(name, help=text)
        command.add_argument(
            "--client", action="append", choices=["claude-code", "codex"], help="default: both"
        )
        command.add_argument("--project", default=".", help="the project's root directory")
        if name != "remove":
            command.add_argument("--dir", help=directory + "; written into the entry when given")
            command.add_argument(
                "--submit", action="store_true", help="the entry offers task_submit as well"
            )
        else:
            command.set_defaults(dir=None)
        if name != "status":
            command.add_argument(
                "--force",
                action="store_true",
                help="also replace or remove an entry this command did not write",
            )
        command.set_defaults(run=_client_status if name == "status" else _client)
    bundle = actions.add_parser(
        "bundle", help="copy the autoroute-client bundle into a project, for ai-rulez to include"
    )
    bundle.add_argument("--project", default=".", help="the project's root directory")
    bundle.add_argument(
        "--to", default="vendor/autoroute-client", help="where, below the project's root"
    )
    bundle.add_argument(
        "--replace", action="store_true", help="replace an older or changed copy of the bundle"
    )
    bundle.set_defaults(run=_client_bundle)
    overhead = actions.add_parser(
        "overhead", help="an estimate of what the installed entry adds to a session's context"
    )
    overhead.add_argument(
        "--submit", action="store_true", help="for an entry that offers task_submit as well"
    )
    overhead.set_defaults(run=_client_overhead)

    tools = commands.add_parser("tools", help="the MCP endpoints of this installation")
    actions = tools.add_subparsers(dest="action", required=True)

    def pinning(command: argparse.ArgumentParser) -> None:
        command.add_argument("--dir", help=directory)
        command.add_argument("--workspace", default=".", help="directory inside the repository")
        command.add_argument("--principal", help="bound principal, when the bindings name several")
        command.add_argument(
            "--mode",
            choices=[mode.value for mode in Mode],
            help="the mode the project is looked at in (default: one it allows)",
        )

    def asking(name: str, text: str) -> argparse.ArgumentParser:
        command = actions.add_parser(name, help=text)
        command.add_argument("--project", required=True, help="project whose policy is applied")
        pinning(command)
        command.add_argument(
            "--timeout", type=float, default=30.0, help="seconds an endpoint is waited for"
        )
        return command

    checked = asking(
        "check", "ask every bound endpoint what it serves, and hold that against the policy"
    )
    checked.set_defaults(run=_tools_check)
    listed = asking("list", "the tools a profile is given now")
    listed.add_argument("--profile", required=True, choices=_PROFILES)
    listed.set_defaults(run=_tools_list)
    drafted = actions.add_parser(
        "draft", help="rules for the tools an endpoint's servers say only read, to be read first"
    )
    drafted.add_argument("--dir", help=directory)
    drafted.add_argument("--endpoint", required=True, help="the bound endpoint to ask")
    drafted.add_argument("--capability", required=True, help="the capability the reads realize")
    drafted.add_argument(
        "--timeout", type=float, default=30.0, help="seconds the endpoint is waited for"
    )
    drafted.set_defaults(run=_tools_draft)

    runtime = commands.add_parser("runtime", help="the vendor clients the router runs")
    actions = runtime.add_subparsers(dest="action", required=True)
    checked = actions.add_parser(
        "check", help="ask each model's client whether a run of it could start here"
    )
    checked.add_argument("--dir", help=directory)
    checked.add_argument("--model", action="append", help="check this model only (repeatable)")
    checked.set_defaults(run=_runtime_check)

    gateways = commands.add_parser("gateway", help="the router beside a GridCTL gateway")
    actions = gateways.add_subparsers(dest="action", required=True)
    fragment = actions.add_parser(
        "fragment", help="the server entry that puts the router into your own stack"
    )
    fragment.add_argument("--dir", help=directory)
    fragment.set_defaults(run=_gateway_fragment)
    stack = actions.add_parser(
        "stack", help="the skeleton of a stack that serves only what some profiles may have"
    )
    stack.add_argument("--project", required=True, help="project whose policy is applied")
    stack.add_argument(
        "--profile", action="append", required=True, choices=_PROFILES, help="may be repeated"
    )
    stack.add_argument("--name", help="the stack's name (default: the one of ADR 0002)")
    stack.add_argument(
        "--token-variable",
        default="AUTOROUTE_GATEWAY_TOKEN",
        type=_variable,
        help="the variable the gateway reads its token from",
    )
    pinning(stack)
    stack.set_defaults(run=_gateway_stack)
    judged = actions.add_parser("check", help="whether a stack file can be what it is meant to be")
    judged.add_argument("file", help="the stack file")
    judged.add_argument(
        "--inbound", action="store_true", help="it is a person's own stack with the router in it"
    )
    judged.add_argument("--project", help="hold its tools against this project's policy")
    judged.add_argument("--profile", action="append", choices=_PROFILES, help="may be repeated")
    judged.add_argument(
        "--installed",
        action="store_true",
        help="also hold the stack against the gridctl installed here",
    )
    judged.add_argument(
        "--allow-submit",
        action="store_true",
        help="with --inbound: the front end is meant to start tasks too (--submit)",
    )
    pinning(judged)
    judged.set_defaults(run=_gateway_check)

    usage = commands.add_parser("usage", help="what the runs of this installation have used")
    actions = usage.add_subparsers(dest="action", required=True)

    def reader(name: str, text: str, *, window: str = "") -> argparse.ArgumentParser:
        command = actions.add_parser(name, help=text)
        command.add_argument("--dir", help=directory)
        command.add_argument(
            "--project", action="append", help="only this project (may be given more than once)"
        )
        if window:
            command.add_argument("--since", type=_moment, help=f"{window} from this moment on")
            command.add_argument("--until", type=_moment, help=f"{window} before this moment")
        return command

    metrics = reader("metrics", "totals in the Prometheus text format")
    metrics.set_defaults(run=_usage_metrics)

    report = reader(
        "report",
        "outcomes, rework and cost by model or by kind of work, of whole runs",
        window="runs accepted",
    )
    report.add_argument(
        "--as-of",
        type=_moment,
        help="what was recorded about those runs before this moment (default: everything)",
    )
    report.add_argument("--by", choices=["model", "task-class"], default="model")
    report.add_argument("--json", action="store_true", help="every column, as JSON")
    report.set_defaults(run=_usage_report)

    ticket = reader("ticket", "the runs of one ticket, without anything the ticket says")
    ticket.add_argument("ticket", help="Jira key")
    ticket.add_argument("--json", action="store_true")
    ticket.set_defaults(run=_usage_ticket)

    log = reader("log", "the usage log, one JSON event per line", window="events")
    log.add_argument("--run", dest="run_id", metavar="RUN", help="only this run")
    log.add_argument(
        "--time",
        choices=["written", "occurred"],
        default="written",
        help="the window is of when each event was written (the default), or of when what it "
        "records happened: an answer turned down when it was decided, a run's end when the "
        "run ended",
    )
    log.set_defaults(run=_usage_log)

    def retention(name: str, text: str) -> argparse.ArgumentParser:
        command = reader(name, text)
        command.add_argument(
            "--older-than-days", type=int, required=True, choices=range(1, 36501), metavar="DAYS"
        )
        return command

    prune = retention(
        "prune",
        "forget runs that ended long ago and have no amount open; totals stay",
    )
    prune.set_defaults(run=_usage_prune)

    write_off = retention(
        "write-off",
        "close what is still open on runs that ended long ago: a held amount without a "
        "charge is no longer waited for, an estimate stands",
    )
    write_off.set_defaults(run=_usage_write_off)

    evaluation.register(commands)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    result: int = args.run(args)
    return result


if __name__ == "__main__":
    sys.exit(main())
