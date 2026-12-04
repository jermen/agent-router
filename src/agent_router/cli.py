"""Small troubleshooting CLI. For now it exposes the contract harness."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml
from pydantic import ValidationError

from . import __version__
from .contracts import CONTRACTS, harness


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
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    result: int = args.run(args)
    return result


if __name__ == "__main__":
    sys.exit(main())
