"""Small troubleshooting CLI: the contract harness, the configuration of an installation
and what its runs have used."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml
from pydantic import ValidationError

from . import __version__
from .budget.account import BudgetError
from .budget.service import Budgets
from .budget.store import USAGE_FILE, Scope, SqliteUsageStore, UsageStoreError
from .config import (
    ConfigError,
    ConfigStore,
    Configuration,
    Refused,
    readiness_problems,
)
from .contracts import CONTRACTS, Mode, Principal, Sensitivity, UseMode, harness
from .telemetry import by_model, by_task_class, render, ticket_summary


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
    problems += [f"schema out of date: {name}" for name in harness.schema_drift(root)]
    for problem in problems:
        print(f"FAIL {problem}", file=sys.stderr)
    print(f"{count} fixtures, scenarios and journeys checked, {len(problems)} problem(s)")
    return 1 if problems else 0


def _config_dir(args: argparse.Namespace) -> Path:
    if args.dir:
        return Path(args.dir)
    home = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(os.environ.get("AGENT_ROUTER_CONFIG_DIR") or Path(home) / "agent-router")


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


def _config_project(args: argparse.Namespace) -> int:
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
    try:
        run = Configuration(store).authorize(
            principal,
            project=args.project,
            mode=Mode(args.mode),
            cwd=workspace,
            record=False,
        )
    except Refused as refused:
        for problem in refused.problems:
            print(f"FAIL {problem}", file=sys.stderr)
        print(f"refused: {refused.code.value}: {refused}")
        return 1
    versions = run.versions
    print(f"workspace       {run.workspace.repository} at {run.workspace.base_revision}")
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
            else store.events(scope, run_id=args.run_id, since=args.since, until=args.until)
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
        closed = [] if store is None else Budgets(store).close_out(scope, before, caller, now)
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-router", description=__doc__)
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
    project.add_argument("project", help="project to select")
    project.add_argument("--dir", help=directory)
    project.add_argument("--workspace", default=".", help="directory inside the repository")
    project.add_argument("--principal", help="bound principal, when the bindings name several")
    project.add_argument("--mode", choices=[mode.value for mode in Mode], default="plan")
    project.add_argument(
        "--sensitivity", choices=[s.value for s in Sensitivity], default="internal"
    )
    project.add_argument(
        "--use-mode", choices=[m.value for m in UseMode], default="personal_interactive"
    )
    project.set_defaults(run=_config_project)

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
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    result: int = args.run(args)
    return result


if __name__ == "__main__":
    sys.exit(main())
