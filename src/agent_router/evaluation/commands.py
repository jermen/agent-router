"""The evaluation commands: ``agent-router eval ...``.

Exit status, for every command here: 0 is yes, 1 is no, and 2 is that the
question could not be answered (a file that cannot be read, results that
cannot be compared) or is not answered yet. What the question is:

``corpus check``
    Is this corpus right? 1: it has a problem. A threshold that takes more
    cases than the least its table asks for is said as a note and is none.
``run``
    Is everything that was chosen, and may be sent, observed now? 0 also
    when all of it was there already. 2: the run stopped early, nothing was
    chosen, or nothing of what was chosen may be sent to this model.
``report``
    Does every model in it hold every role the thresholds ask about, in
    every kind of work they name, up to the highest risk they name? 1:
    something measured is against one (more cases would not change it), or
    the corpus's own answers do not all pass. 2: nothing is against any, and
    not all of it is shown; or no model's result is in it, as in a report of
    the corpus's own answers alone.
``compare``
    Did the later result hold? 1: it regressed, whatever else could not be
    compared. 2: nothing that was compared got worse, and something was not
    compared: a case was not asked again, or a model of the files is
    counted on one side only, because none of its observations is counted
    on this corpus under these thresholds (``--model`` names the models to
    compare, and leaves the others out by the operator's word).
``regressions``
    Is everything the index names in the repository? 1: something is not.

``run``, ``report``, ``qualify`` and ``compare`` answer 2 on a corpus whose
rules make something else of one of its own answers or examples than its
author did: nothing is asked, counted or proposed on rules that are known
to be wrong. Every command answers 2 under thresholds nothing could meet
(a share of 100 %): such a table is not read as thresholds at all. And
``report``, ``qualify`` and ``compare`` answer 2 for a file a run is adding
to: it is read when the run has ended.

Nothing here installs anything. ``qualify`` prints a registry for a person
to read, sign off and put in place by hand.
"""

from __future__ import annotations

import argparse
import json
import math
import shlex
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from agent_router.contracts.base import Sensitivity
from agent_router.contracts.evaluation import EVAL_ROLES, EvalAnnotation, EvalThresholds
from agent_router.contracts.registry import ModelRegistry

from . import corpus as corpora
from . import judge, qualify, regressions, report, runner
from .subject import Command, Described, Reference, Subject


class _Unanswered(Exception):
    """The question could not be answered. The message is for the person who asked."""


def _loaded(root: str) -> tuple[corpora.Corpus, EvalThresholds]:
    try:
        return corpora.load(Path(root)), corpora.thresholds_of(Path(root))
    except corpora.CorpusError as error:
        raise _Unanswered("\n".join(error.problems)) from None


def _unsound(error: judge.Unsound) -> _Unanswered:
    return _Unanswered(
        "\n".join(
            [
                *(f"problem: {problem}" for problem in error.problems),
                "the corpus does not judge its own answers as its authors did (`eval corpus "
                "check` says the same): nothing is asked, counted or proposed on it",
            ]
        )
    )


def _observations(files: Sequence[str]) -> list[Any]:
    missing = [name for name in files if not Path(name).is_file()]
    if missing:
        raise _Unanswered(f"no such file of observations: {', '.join(missing)}")
    try:
        return runner.merged([Path(name) for name in files])
    except runner.StoreError as error:
        raise _Unanswered(str(error)) from None


def _annotations(file: str | None) -> list[EvalAnnotation]:
    if file is None:
        return []
    found: list[EvalAnnotation] = []
    try:
        # A person's word decides what an expression only read: the file is held to
        # what a file of observations is held to.
        lines = runner.owned(Path(file)).decode("utf-8").split("\n")
    except runner.StoreError as error:
        raise _Unanswered(str(error)) from None
    except UnicodeDecodeError:
        raise _Unanswered(f"{Path(file).name} cannot be read") from None
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            found.append(EvalAnnotation.parse(json.loads(line)))
        except (ValidationError, ValueError, RecursionError):
            raise _Unanswered(f"{Path(file).name}, line {number}: not an annotation") from None
    return found


def _corpus_check(args: argparse.Namespace) -> int:
    # First, and before the corpus is opened: what is said about a corpus that cannot be
    # loaded names its cases and files too, and is held against the list like the rest.
    deny: list[str] = []
    if args.deny is not None:
        try:
            deny = [
                line.strip()
                for line in Path(args.deny).read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.startswith("#")
            ]
        except (OSError, UnicodeDecodeError):
            raise _Unanswered(f"{Path(args.deny).name} cannot be read") from None
    try:
        corpus, thresholds = corpora.load(Path(args.root)), corpora.thresholds_of(Path(args.root))
    except corpora.CorpusError as error:
        raise _Unanswered("\n".join(corpora.speakable(error.problems, deny))) from None
    problems = (
        corpora.inconsistencies(corpus) + judge.unpassable(corpus) + corpora.lint(corpus, deny)
    )
    for problem in corpora.speakable(problems, deny):
        print(f"problem: {problem}")
    # No fault of the table: it decides on more cases than the least it names.
    for note in qualify.beyond_the_minimum(thresholds):
        print(f"note: thresholds: {note}")
    # No problem of the corpus: what it can show at most, before a run is paid for.
    shown = qualify.reach_said(qualify.reach(corpus.cases.values(), thresholds))
    for line in corpora.speakable(shown, deny):
        print(f"at most: {line}")
    # The digest of the manifest that is on disk, which is the one that was held
    # against the files.
    print(
        corpora.speakable(
            [
                f"corpus {corpus.manifest.version} ({corpus.digest}): {len(corpus.cases)} "
                f"case(s), {len(problems)} problem(s)"
            ],
            deny,
        )[0]
    )
    return 1 if problems else 0


def _corpus_pin(args: argparse.Namespace) -> int:
    try:
        manifest = corpora.write_manifest(Path(args.root), args.version, args.description)
    except corpora.CorpusError as error:
        raise _Unanswered("\n".join(error.problems)) from None
    print(f"corpus {manifest.version}: {len(manifest.cases)} case(s) pinned")
    return 0


def _subject(
    args: argparse.Namespace, corpus: corpora.Corpus
) -> tuple[Subject, Sensitivity | None]:
    if args.reference:
        if args.program is not None:
            raise _Unanswered("--reference asks nobody: it takes no program")
        return Reference(corpus), None
    try:
        program = shlex.split(args.program or "")
    except ValueError:
        raise _Unanswered("--program is a command line, quoted as a shell quotes one") from None
    lacking = [
        f"--{name.replace('_', '-')}"
        for name in ("model", "model_name", "adapter", "adapter_version", "may_receive")
        if getattr(args, name) is None
    ]
    if not program:
        lacking.append("--program")
    if lacking:
        raise _Unanswered(
            f"to ask a model, say what is asked and what it may be sent: {', '.join(lacking)} "
            "is not said (or --reference, to ask nobody)"
        )
    described = Described(
        model=args.model,
        model_name=args.model_name,
        adapter=args.adapter,
        adapter_version=args.adapter_version,
        registry_version=args.registry_version,
        policy_version=args.policy_version,
    )
    if not (math.isfinite(args.timeout) and args.timeout > 0):
        # Or every case would be a timeout, and counted as the model's.
        raise _Unanswered("--timeout is a number of seconds above zero")
    try:
        command = Command(program, described, timeout_s=args.timeout)
    except ValueError as error:
        raise _Unanswered(f"--adapter: {error}") from None
    return command, Sensitivity(args.may_receive)


def _run(args: argparse.Namespace) -> int:
    corpus, thresholds = _loaded(args.root)
    subject, may_receive = _subject(args, corpus)
    try:
        budget = Decimal(args.budget) if args.budget is not None else None
    except InvalidOperation:
        raise _Unanswered("--budget is an amount in US dollars") from None
    if budget is not None and not (budget.is_finite() and budget > 0):
        raise _Unanswered("--budget is an amount in US dollars above zero")
    if args.limit is not None and args.limit < 1:
        raise _Unanswered("--limit is a number of questions, one at least")
    try:
        outcome = runner.run(
            corpus,
            thresholds,
            subject,
            arm=args.arm,
            store=Path(args.out),
            clock=lambda: datetime.now(UTC),
            may_receive=may_receive,
            roles=args.role or None,
            cases=args.case or None,
            budget=budget,
            limit=args.limit,
            said=lambda line: print(line, file=sys.stderr),
        )
    except judge.Unsound as error:
        raise _unsound(error) from None
    except (runner.StoreError, runner.Refused, ValidationError) as error:
        raise _Unanswered(
            str(error)
            if isinstance(error, runner.StoreError | runner.Refused)
            else "what is asked is not named "
            "as the contract names it (IDs are lowercase words with dashes)"
        ) from None
    print(f"asked {outcome.asked}, already there {outcome.kept}")
    if outcome.withheld:
        print(
            f"not sent, more sensitive than this model may be sent: {', '.join(outcome.withheld)}"
        )
    if outcome.stopped is not None:
        print(f"stopped early: {outcome.stopped}")
        return 2
    if outcome.chosen == 0:
        print("nothing was chosen: no case of the corpus is of that role and that name")
        return 2
    if outcome.asked == 0 and outcome.kept == 0:
        print("nothing was asked: nothing of what was chosen may be sent to this model")
        return 2
    return 0


def _counted(args: argparse.Namespace, files: Sequence[str]) -> tuple[Any, EvalThresholds, Any]:
    corpus, thresholds = _loaded(args.root)
    observations = _observations(files)
    try:
        counted = report.count(
            corpus, thresholds, observations, _annotations(getattr(args, "annotations", None))
        )
    except judge.Unsound as error:
        raise _unsound(error) from None
    # Whose they were, and why: the report has the number alone.
    left = report.passed_over_said(counted.passed_over)
    if left and not counted.report.subjects:
        raise _Unanswered(
            "\n".join(
                [
                    *left,
                    f"nothing is counted: this is corpus {corpus.digest} under thresholds "
                    f"{thresholds.content_digest()}, and an observation is counted on the "
                    "corpus and the thresholds it names, by a version of the program that "
                    "reads that corpus",
                ]
            )
        )
    for line in left:
        print(line, file=sys.stderr)
    return corpus, thresholds, counted


def _report(args: argparse.Namespace) -> int:
    _, thresholds, counted = _counted(args, args.observations)
    standings = qualify.standings(counted.report, thresholds)
    if args.to_read:
        # For whoever reads the answers: each with the digest an annotation names.
        print("\n".join(report.to_read_said(counted.to_read)))
    elif args.json:
        print(counted.report.canonical_json())
    else:
        print(report.render(counted.report), end="")
        if standings:
            print()
            print(qualify.render(standings), end="")
    return {"met": 0, "not_met": 1, "undecided": 2}[qualify.verdict(standings)[0]]


def _qualify(args: argparse.Namespace) -> int:
    _, thresholds, counted = _counted(args, args.observations)
    try:
        document = yaml.safe_load(Path(args.registry).read_text(encoding="utf-8"))
        current = ModelRegistry.parse(document)
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError, ValueError):
        raise _Unanswered(f"{Path(args.registry).name} is not a model registry") from None
    try:
        on = date.fromisoformat(args.on) if args.on is not None else datetime.now(UTC).date()
    except ValueError:
        raise _Unanswered("--on is a date (YYYY-MM-DD)") from None
    try:
        proposal = qualify.registry(
            current, [counted.report], thresholds, version=args.version, tier=args.tier, on=on
        )
    except qualify.Refused as error:
        raise _Unanswered(str(error)) from None
    except (ValidationError, ValueError):
        raise _Unanswered(
            "no registry can be made of this: the version, or what the report shows, does not "
            "fit the registry's contract"
        ) from None
    for note in proposal.notes:
        print(note, file=sys.stderr)
    print(
        "# A proposal. Nothing was installed: a person reads it, signs it off and puts it in "
        "place.",
    )
    print(
        yaml.safe_dump(
            json.loads(proposal.registry.canonical_json()), sort_keys=False, allow_unicode=True
        ),
        end="",
    )
    return 0


def _compare(args: argparse.Namespace) -> int:
    corpus, thresholds = _loaded(args.root)
    was, now = _observations(args.earlier), _observations(args.later)
    only = sorted(set(args.model or ()))
    if only:
        # By the operator's word: the other models of these files are no part of the question.
        # Left out before counting, so that nothing of them is passed over either; the
        # comparison leaves them out on its own as well (``regressions.compare``).
        was = [one for one in was if one.pins.model in only]
        now = [one for one in now if one.pins.model in only]
        absent = [model for model in only if all(one.pins.model != model for one in was)]
        if absent == only:
            # Nothing of what was asked for can be compared. With one that can, it is,
            # and the others are said beside it (``Compared.absent``).
            raise _Unanswered(
                f"--model: the earlier files hold no observation of {', '.join(absent)}"
            )
    try:
        earlier = report.count(corpus, thresholds, was)
        later = report.count(corpus, thresholds, now)
    except judge.Unsound as error:
        raise _unsound(error) from None
    try:
        compared = regressions.compare(corpus, earlier, later, thresholds.regression, only)
    except regressions.NotComparable as error:
        raise _Unanswered(str(error)) from None
    notes = [f"every model but {', '.join(only)} (--model)"] if only else []
    notes += [
        f"{which}: {line}"
        for which, counted in (("earlier", earlier), ("later", later))
        for line in report.passed_over_said(counted.passed_over)
    ]
    if compared.uncounted or compared.twice:
        notes.append(
            "a model is compared on the corpus and under the thresholds it was asked on; "
            "or name the models to compare (--model), and the others are left out"
        )
    print(regressions.render(compared, thresholds.regression, notes), end="")
    return {"held": 0, "regressed": 1, "undecided": 2}[compared.verdict]


def _regressions(args: argparse.Namespace) -> int:
    root = Path(args.root)
    try:
        found = regressions.index(root / args.index)
    except regressions.LifecycleError as error:
        raise _Unanswered(str(error)) from None
    if args.tests:
        # For a test runner: `pytest $(agent-router eval regressions --tests)`.
        print("\n".join(regressions.selection(found)))
        return 0
    problems = regressions.lifecycle(found, root)
    for problem in problems:
        print(f"problem: {problem}")
    for name, ticket, lacking in regressions.owed(found):
        print(f"owed: {name} ({ticket}): {lacking}")
    print(
        f"{len(found.behaviours)} behaviour(s), {len(regressions.selection(found))} test(s), "
        f"{len(regressions.owed(found))} with something owed, {len(problems)} problem(s)"
    )
    return 1 if problems else 0


def _answered(run: Any) -> Any:
    def wrapped(args: argparse.Namespace) -> int:
        try:
            result: int = run(args)
            return result
        except _Unanswered as error:
            print(str(error), file=sys.stderr)
            return 2
        except OSError as error:
            # A file that could not be opened or written is no answer, and it is not a "no".
            where = Path(str(error.filename)).name if error.filename else "a file"
            print(f"{where}: {error.strerror or type(error).__name__}", file=sys.stderr)
            return 2

    return wrapped


def register(commands: Any) -> None:
    """Add ``eval`` and what is under it to the program's commands."""
    evaluation = commands.add_parser("eval", help="the evaluation corpus, runs and reports")
    actions = evaluation.add_subparsers(dest="action", required=True)
    root = "the corpus's directory (corpus.yaml, thresholds.yaml, cases/, snapshots/)"

    corpus = actions.add_parser("corpus", help="check or pin a corpus")
    about = corpus.add_subparsers(dest="about", required=True)
    check = about.add_parser("check", help="read a corpus and say what is wrong with it")
    check.add_argument("root", help=root)
    check.add_argument("--deny", help="a file of words no case may hold, one a line")
    check.set_defaults(run=_answered(_corpus_check))
    pin = about.add_parser("pin", help="write the manifest of the cases and trees as they are")
    pin.add_argument("root", help=root)
    pin.add_argument("--version", required=True)
    pin.add_argument("--description", required=True)
    pin.set_defaults(run=_answered(_corpus_pin))

    run = actions.add_parser(
        "run",
        help="ask a model the cases it has not been asked yet",
        description="Asks through a program you name: it is handed one EvalRequest as JSON "
        "on its standard input and prints one EvalReply. With --reference nobody is asked: "
        "every case is answered with the answer its author wrote.",
    )
    run.add_argument("root", help=root)
    run.add_argument("--out", required=True, help="the file the observations are appended to")
    run.add_argument("--arm", choices=("baseline", "candidate"), default="candidate")
    run.add_argument("--reference", action="store_true", help="answer with the corpus's own")
    run.add_argument("--model", help="the model's ID in the registry")
    run.add_argument("--model-name", help="the model as its provider names it")
    run.add_argument("--adapter", help="what runs it")
    run.add_argument("--adapter-version")
    run.add_argument("--registry-version")
    run.add_argument(
        "--policy-version", help="the policy in force, as a run names it (<trusted>/<project>)"
    )
    run.add_argument(
        "--may-receive",
        choices=[level.value for level in Sensitivity],
        help="the most sensitive data this model may be sent: cases above it are not sent",
    )
    run.add_argument("--role", action="append", choices=EVAL_ROLES, help="only this role")
    run.add_argument("--case", action="append", help="only this case")
    run.add_argument("--budget", help="stop once this many US dollars of known cost are spent")
    run.add_argument("--limit", type=int, help="stop after this many questions")
    run.add_argument("--timeout", type=float, default=600.0, help="seconds for one answer")
    run.add_argument(
        "--program",
        help="the program that asks the model, with its arguments, as one quoted word: it is "
        "split as a shell splits it and started without a shell",
    )
    run.set_defaults(run=_answered(_run))

    shown = actions.add_parser("report", help="what a set of observations shows")
    shown.add_argument("root", help=root)
    shown.add_argument("observations", nargs="+", help="files of observations")
    shown.add_argument("--annotations", help="a file of what people made of the answers")
    shown.add_argument("--json", action="store_true", help="the report as its contract")
    shown.add_argument(
        "--to-read",
        action="store_true",
        help="instead of the report: the answers an expression read and no person has, each "
        "with the digest an annotation names",
    )
    shown.set_defaults(run=_answered(_report))

    proposed = actions.add_parser(
        "qualify", help="print a model registry in which evaluated roles rest on the report"
    )
    proposed.add_argument("root", help=root)
    proposed.add_argument("observations", nargs="+", help="files of observations")
    proposed.add_argument("--registry", required=True, help="the registry as it is now")
    proposed.add_argument("--version", required=True, help="the version of the proposed one")
    proposed.add_argument("--tier", type=int, default=1, help="the tier of what is qualified")
    proposed.add_argument("--on", help="the day of the evaluation (default: today, UTC)")
    proposed.add_argument("--annotations", help="a file of what people made of the answers")
    proposed.set_defaults(run=_answered(_qualify))

    compared = actions.add_parser(
        "compare", help="whether a later result is worse than an earlier one of the same cases"
    )
    compared.add_argument("root", help=root)
    compared.add_argument("--earlier", nargs="+", required=True, help="files of observations")
    compared.add_argument("--later", nargs="+", required=True, help="files of observations")
    compared.add_argument(
        "--model",
        action="append",
        help="compare only this model (its ID in the registry); the others are left out",
    )
    compared.set_defaults(run=_answered(_compare))

    kept = actions.add_parser(
        "regressions", help="the router's own behaviours, and the tests that hold each"
    )
    kept.add_argument("--root", default=".", help="repository root")
    kept.add_argument(
        "--index",
        default=f"evaluation/v1/{regressions.LIFECYCLE}",
        help="the index, from the repository root",
    )
    kept.add_argument("--tests", action="store_true", help="print the tests, one a line")
    kept.set_defaults(run=_answered(_regressions))
