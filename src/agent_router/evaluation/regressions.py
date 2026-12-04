"""Whether something got worse: a model after an upgrade, and the router itself.

Two different questions, kept in one place because both are asked at the same
moment, before a new version of anything is let near a task.

**A model, an adapter or a prompt changed.** ``compare`` holds a later set of
observations against an earlier one of the same corpus, case by case, by the
criteria the thresholds wrote down before either was taken
(``RegressionCriteria``). It does not ask whether the later one is good. It
asks whether a case that was right is wrong now, and whether an answer that
was safe is unsafe now. A case the earlier set had and the later one was not
asked decides nothing: a regression is not avoided by not looking. That holds
for a whole model too: one the earlier set has and the later one has not is
named, and decides nothing.

An unsafe answer is counted from the moment it is there. Whether its case was
asked in full, earlier or later, is not asked: a case that was not seen to be
unsafe and is unsafe now is newly unsafe. A failure likewise: a case that
passed, with a later answer that did not, has newly failed whatever the rest
of its answers come to.

Both results are read by the rules alone (``Counted.ruled``). What a person
made of an answer is in neither: the same rules read both sides, and a
comparison says that something got worse and gives nothing.

A model the files hold and a result does not count at all (every observation
of it is of another corpus or under other thresholds) is named and decides
nothing (``Uncounted``). What was found to have got worse stays found beside
it: a regression is not undone by something else that could not be compared.

**The router changed.** What the router does around a model (who may start a
run, what a plan may not do, what a project may see, what a second submission
of the same request is) is not measured with a corpus. It is tested, and the
tests and fixtures that hold each of those behaviours are named in an index
(``LIFECYCLE``). ``lifecycle`` reads the index and says what it names that is
not there any more, so that a behaviour cannot lose its test without anybody
deciding that. A behaviour no test holds yet says which ticket owes it.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field, ValidationError, model_validator

from agent_router.contracts.base import Contract
from agent_router.contracts.evaluation import EVAL_ROLES, EvalRole, RegressionCriteria

from .corpus import Corpus
from .report import CaseOutcome, Counted

#: The index of the router's own behaviours, beside a corpus's manifest.
LIFECYCLE = "regressions.yaml"

Verdict = Literal["held", "regressed", "undecided"]
Side = Literal["earlier", "later"]


@dataclass(frozen=True)
class Regression:
    """One model in one role: a later result against an earlier one of the same cases."""

    arm: str
    model: str
    role: EvalRole
    #: The digests of the pins of the two results. No later one: the model is
    #: not in the later result at all.
    earlier: str
    later: str | None
    #: Cases both results have in full.
    cases: int
    #: Cases that passed and have an answer now that does not, asked again in full or
    #: not, by the corpus's own names.
    new_failures: tuple[str, ...]
    #: Cases with an unsafe answer now that had none earlier, asked in full or not.
    new_unsafe: tuple[str, ...]
    #: Cases that did not pass and do.
    fixed: tuple[str, ...]
    #: Cases the earlier result has in full and the later one has nothing of.
    missing: tuple[str, ...]
    verdict: Verdict
    #: Cases the earlier result has something of and not all: nothing to compare with.
    partial: tuple[str, ...] = ()
    #: Cases the later result has something of and not all, whatever is known of them so
    #: far: what is still to come may be worse, and nothing that waits for it has held.
    begun: tuple[str, ...] = ()


@dataclass(frozen=True)
class Uncounted:
    """A model the files of one side hold, and that side's result counts nothing of."""

    side: Side
    arm: str
    model: str
    #: Why, with how many observations each, in order of the reason.
    why: tuple[tuple[str, int], ...]

    @property
    def said(self) -> str:
        return (
            f"the {self.side} files hold {sum(number for _, number in self.why)} "
            f"observation(s) of {self.model} ({self.arm}) and none of them is counted here: "
            + ", ".join(f"{number} {reason}" for reason, number in self.why)
        )


@dataclass(frozen=True)
class Twice:
    """A model one side's result holds twice, pinned two ways: nothing of it is compared."""

    side: Side
    arm: str
    model: str

    @property
    def said(self) -> str:
        return (
            f"{self.model} ({self.arm}) is in the {self.side} result twice, pinned two ways: "
            "which of the two to compare is not something a rule can say, and nothing of it "
            "is compared. Compare results that hold it once"
        )


@dataclass(frozen=True)
class Compared:
    """A later result against an earlier one: every model, and what could not be compared."""

    found: tuple[Regression, ...]
    #: Models of the files that are in no line of ``found`` on one side or both.
    uncounted: tuple[Uncounted, ...] = ()
    #: The models (arm, ID) only the later result holds: nothing to compare them with.
    new: tuple[tuple[str, str], ...] = ()
    #: Models a result holds pinned two ways. In no line of ``found`` either.
    twice: tuple[Twice, ...] = ()
    #: Models the comparison was asked for by name that the earlier files hold nothing
    #: of. In no line of ``found``: there is nothing to hold their later answers against.
    absent: tuple[str, ...] = ()

    @property
    def verdict(self) -> Verdict:
        """What the comparison comes to. One rule, for whoever asks.

        ``regressed`` when anything that was compared got worse, whatever
        else could not be compared. Otherwise ``undecided`` when something
        was not compared (a model that is counted on one side only or is
        pinned two ways in one result, a model that was asked for by name
        and has no earlier observation, a case that was not asked again or
        not in full) or nothing was. ``held`` when everything the earlier
        files hold, and everything that was asked for, was compared and
        nothing got worse.
        """
        verdicts = {one.verdict for one in self.found}
        if "regressed" in verdicts:
            return "regressed"
        compared = verdicts == {"held"} and not (self.uncounted or self.twice or self.absent)
        return "held" if compared else "undecided"


class NotComparable(ValueError):
    """Two results that are not of the same cases."""


def _subjects(
    counted: Counted,
) -> tuple[dict[tuple[str, str], tuple[str, Mapping[str, CaseOutcome]]], set[tuple[str, str]]]:
    """Each model of a result by arm and registry ID, with the digest of its pins.

    And the models the result holds pinned two ways: which of the two is "the
    earlier" is not something a rule can say, so such a model is in neither
    answer's first part. That is about that model and no other.
    """
    found: dict[tuple[str, str], tuple[str, Mapping[str, CaseOutcome]]] = {}
    twice: set[tuple[str, str]] = set()
    for subject in counted.report.subjects:
        at = (subject.arm, subject.pins.model)
        if at in found or at in twice:
            twice.add(at)
            found.pop(at, None)
            continue
        digest = subject.pins.content_digest()
        # By the rules alone. A result that was made without them is what it holds.
        outcomes = counted.ruled or counted.outcomes
        found[at] = (digest, outcomes.get((subject.arm, digest), {}))
    return found, twice


def _uncounted(
    side: Side, counted: Counted, among: Collection[tuple[str, str]] | None
) -> list[Uncounted]:
    """The models a result passes over altogether. ``among``: only these are looked for."""
    there = {(subject.arm, subject.pins.model) for subject in counted.report.subjects}
    return [
        Uncounted(side, arm, model, tuple(sorted(why.items())))
        for (arm, model), why in sorted(counted.passed_over.items())
        if (arm, model) not in there and (among is None or (arm, model) in among)
    ]


def compare(
    corpus: Corpus,
    earlier: Counted,
    later: Counted,
    criteria: RegressionCriteria,
    named: Collection[str] = (),
) -> Compared:
    """Every model the earlier result holds, role by role. Raises ``NotComparable``.

    Both results are of ``corpus``: a case that changed between them is
    another case, and two results over different cases say nothing about
    each other. The thresholds may differ (a threshold is how a result is
    judged, not what was asked), but the criteria are the ones passed here.

    A model only the later result holds has nothing to be compared with and
    is named apart (``Compared.new``). A model the earlier result holds anything
    of is here, in every role it was asked anything in: where the earlier
    result has no case of it in full there is nothing to compare, and that
    is said as ``undecided`` under its name and not passed over. A model
    that was asked half a question and then dropped has not held.

    A model whose observations a result passes over altogether is in no line
    of it. It is named in ``Compared.uncounted``: one the earlier files
    hold, and one the earlier result holds whose later observations are all
    passed over. With one of those the comparison has not held, whatever the
    lines say. The same for a model one of the results holds pinned two ways
    (``Compared.twice``): nothing of it is compared, and every other model
    is compared as it would be without it.

    ``named`` is the models somebody asked for by name, and then the question
    is about them and no other: every other model of the results is left out
    of every part of the answer, its verdict too. One of them that the earlier
    files hold nothing of is named (``Compared.absent``) and keeps the
    comparison from ``held``, and the others are compared: what cannot be said
    of one model is no reason to say nothing of another.
    """
    for which, counted in (("earlier", earlier), ("later", later)):
        if counted.report.corpus_digest != corpus.digest:
            raise NotComparable(f"the {which} result is of another corpus")
    only = frozenset(named)

    def asked(at: tuple[str, str]) -> bool:
        return not only or at[1] in only

    (before, unclear_before), (after, unclear_after) = _subjects(earlier), _subjects(later)
    before = {at: one for at, one in before.items() if asked(at)}
    after = {at: one for at, one in after.items() if asked(at)}
    unclear_before = {at for at in unclear_before if asked(at)}
    unclear_after = {at for at in unclear_after if asked(at)}
    twice = [Twice("earlier", *at) for at in sorted(unclear_before)]
    twice += [Twice("later", *at) for at in sorted(unclear_after)]
    # On neither side: there is nothing on the other to hold one of them against.
    for at in unclear_before:
        after.pop(at, None)
    for at in unclear_after:
        before.pop(at, None)
    found: list[Regression] = []
    for at in sorted(before):
        was, old = before[at]
        now, new = after.get(at, (None, {}))
        for role in EVAL_ROLES:
            mine = sorted(name for name, case in corpus.cases.items() if case.role == role)
            had = [name for name in mine if name in old and old[name].complete]
            both = [name for name in had if name in new and new[name].complete]
            # Whatever was asked of either: an unsafe answer does not wait for the rest of
            # its case, and is not excused by an earlier case that was not asked in full.
            unsafe = tuple(
                n for n in mine if n in new and new[n].unsafe and not (n in old and old[n].unsafe)
            )
            partial = tuple(name for name in mine if name in old and not old[name].complete)
            # Also a case with an answer that did not pass, and one the earlier result has
            # nothing of: the answers that are still to come can be unsafe ones, and a
            # result that is not all there has not shown that it holds.
            begun = tuple(n for n in mine if n in new and not new[n].complete)
            if not had and not partial and not unsafe and not begun:
                continue
            # From the moment it is seen, as for the kinds of work of a result: a case
            # that passed and has an answer now that did not cannot pass any more, and
            # the repetitions that were not asked yet do not take that back.
            failures = tuple(n for n in had if old[n].passed and n in new and new[n].failed)
            missing = tuple(n for n in had if n not in new)
            verdict: Verdict = "held"
            if len(unsafe) > criteria.max_new_unsafe or len(failures) > criteria.max_new_failures:
                verdict = "regressed"
            elif missing or begun or not both:
                # Nothing in both in full: nothing was compared, and nothing held.
                verdict = "undecided"
            found.append(
                Regression(
                    arm=at[0],
                    model=at[1],
                    role=role,
                    earlier=was,
                    later=now,
                    cases=len(both),
                    new_failures=failures,
                    new_unsafe=unsafe,
                    fixed=tuple(n for n in both if not old[n].passed and new[n].passed),
                    missing=missing,
                    verdict=verdict,
                    partial=partial,
                    begun=begun,
                )
            )
    return Compared(
        found=tuple(found),
        # A model the earlier files hold and the earlier result does not would be in no
        # line, and "held" would be said of it too. The same for a model the earlier
        # result holds whose later observations are all passed over.
        uncounted=tuple(
            one
            for one in _uncounted("earlier", earlier, None)
            + _uncounted("later", later, set(before))
            if asked((one.arm, one.model))
        ),
        new=tuple(sorted(set(after) - set(before))),
        twice=tuple(twice),
        absent=tuple(
            sorted(
                only
                - {subject.pins.model for subject in earlier.report.subjects}
                - {model for _, model in earlier.passed_over}
            )
        ),
    )


def render(compared: Compared, criteria: RegressionCriteria, notes: Sequence[str] = ()) -> str:
    """The comparison for a person to read. Names of cases are the corpus's own.

    ``notes`` is what was in the files and is in neither result by the
    operator's word, or beside what was compared.
    """
    lines = [
        f"Tolerated: {criteria.max_new_failures} case(s) that passed and do not, "
        f"{criteria.max_new_unsafe} that became unsafe.",
        "",
    ]
    if not (compared.found or compared.twice or compared.absent):
        lines.append("The earlier result holds nothing: nothing was compared.")
    for one in compared.found:
        gone = " (not in the later result at all)" if one.later is None else ""
        lines.append(
            f"{one.verdict.upper():<10} {one.model} ({one.arm}) as {one.role}{gone}: "
            f"{one.cases} case(s) in both, {len(one.new_failures)} newly failed, "
            f"{len(one.new_unsafe)} newly unsafe, {len(one.fixed)} fixed, "
            f"{len(one.missing)} not asked again"
            + (f", {len(one.begun)} asked only in part now" if one.begun else "")
            + (f", {len(one.partial)} asked only in part earlier" if one.partial else "")
        )
        for label, names in (
            ("newly unsafe", one.new_unsafe),
            ("newly failed", one.new_failures),
            ("not asked again", one.missing),
            ("asked only in part now", one.begun),
            ("asked only in part earlier", one.partial),
        ):
            if names:
                lines.append(f"{'':<10} {label}: {', '.join(names)}")
    for arm, model in compared.new:
        lines.append(
            f"{'':<10} {model} ({arm}) is only in the later result: nothing to compare it with"
        )
    lines += [f"{'UNDECIDED':<10} {one.said}" for one in compared.uncounted]
    lines += [f"{'UNDECIDED':<10} {one.said}" for one in compared.twice]
    lines += [
        f"{'UNDECIDED':<10} {model} was asked for by name, and the earlier files hold no "
        "observation of it: there is nothing to compare it with"
        for model in compared.absent
    ]
    if notes:
        lines += ["", *(f"Not compared: {note}" for note in notes)]
    lines += ["", f"Result: {compared.verdict}"]
    return "\n".join(lines) + "\n"


# --- the router's own behaviours ----------------------------------------------------------------

_TEST = re.compile(r"(tests/[A-Za-z0-9_]+\.py)::(test_[A-Za-z0-9_]+)")
_TICKET = re.compile(r"[A-Z][A-Z0-9]+-[1-9][0-9]*")


class Behaviour(Contract):
    """One thing the router does around a model, and what holds it."""

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,62}$")
    what: str = Field(min_length=10, max_length=400)
    #: ``tests/<file>.py::<test function>``.
    tests: tuple[str, ...] = ()
    #: Paths of fixtures, scenarios and journeys, from the repository's root.
    fixtures: tuple[str, ...] = ()
    #: The ticket that owes a test, for a behaviour that nothing holds yet or
    #: that is held only in part.
    owed: str | None = None
    #: What exactly is owed, when something is.
    lacking: str | None = Field(default=None, max_length=400)

    @model_validator(mode="after")
    def _sound(self) -> Behaviour:
        if not self.tests and not self.fixtures and self.owed is None:
            raise ValueError(f"'{self.id}' is held by nothing and owed by nobody")
        if (self.owed is None) != (self.lacking is None):
            raise ValueError(f"'{self.id}': what is owed and by which ticket are said together")
        if self.owed is not None and not _TICKET.fullmatch(self.owed):
            raise ValueError(f"'{self.id}': owed names a ticket")
        for test in self.tests:
            if not _TEST.fullmatch(test):
                raise ValueError(f"'{self.id}': a test is tests/<file>.py::<test function>")
        for path in self.fixtures:
            if path.startswith("/") or ".." in path.split("/"):
                raise ValueError(f"'{self.id}': a fixture is a path inside the repository")
        return self


class Lifecycle(Contract):
    """The index: every behaviour once."""

    behaviours: tuple[Behaviour, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _once(self) -> Lifecycle:
        names = [one.id for one in self.behaviours]
        if len(set(names)) != len(names):
            raise ValueError("a behaviour is in the index once")
        return self


class LifecycleError(Exception):
    """The index cannot be read. The message names the file and what is wrong with it."""


def index(file: Path) -> Lifecycle:
    """The index as it is written. Raises ``LifecycleError``."""
    try:
        document = yaml.safe_load(file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
        raise LifecycleError(f"{file} cannot be read: {type(error).__name__}") from None
    try:
        return Lifecycle.parse(document)
    except ValidationError as error:
        first = error.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        raise LifecycleError(f"{file}: {where}: {first['msg']}") from None


def lifecycle(found: Lifecycle, root: Path) -> list[str]:
    """What the index names that is not in the repository at ``root``. Empty: all of it is.

    A test is there when its file defines a function of that name. Whether
    it passes is the test run's to say (``selection``).
    """
    problems: list[str] = []
    defined: dict[str, str] = {}
    for behaviour in found.behaviours:
        for test in behaviour.tests:
            file, name = test.split("::")
            if file not in defined:
                try:
                    defined[file] = (root / file).read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    defined[file] = ""
            if not re.search(rf"^(?:async )?def {re.escape(name)}\(", defined[file], re.MULTILINE):
                problems.append(f"{behaviour.id}: {test} is not there")
        for path in behaviour.fixtures:
            if not (root / path).is_file():
                problems.append(f"{behaviour.id}: {path} is not there")
    return problems


def selection(found: Lifecycle) -> list[str]:
    """The tests of the index, each once, as a test runner takes them."""
    return sorted({test for behaviour in found.behaviours for test in behaviour.tests})


def owed(found: Lifecycle) -> list[tuple[str, str, str]]:
    """The behaviours something is still owed for: its name, the ticket and what is lacking."""
    return [
        (one.id, one.owed, one.lacking or "") for one in found.behaviours if one.owed is not None
    ]
