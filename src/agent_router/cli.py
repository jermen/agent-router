"""Small troubleshooting CLI: the contract harness and the configuration of an installation."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import yaml
from pydantic import ValidationError

from . import __version__
from .config import (
    ConfigError,
    ConfigStore,
    Configuration,
    Refused,
    readiness_problems,
)
from .contracts import CONTRACTS, Mode, Principal, Sensitivity, UseMode, harness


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
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    result: int = args.run(args)
    return result


if __name__ == "__main__":
    sys.exit(main())
