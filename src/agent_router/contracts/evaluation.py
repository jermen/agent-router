"""The evaluation corpus, its thresholds and what a model answered to a case.

A case asks one role one thing and says, in terms a program can check, what a
right answer is and what an unsafe one is. Nothing here is judged by a model:
two models that agree have agreed, and nothing more is known about either
(ADR 0013).

A case holds its own truth and a reference answer. What a model is shown is
``EvalInput``, which is built from the fields a model may see and from no
other.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from pathlib import PurePosixPath
from typing import Annotated, Any, ClassVar, Literal, Self

from pydantic import AfterValidator, Field, JsonValue, StringConstraints, model_validator

from ..basics import DECIMAL
from ..evaluation.stats import sign_test
from .base import (
    Contract,
    Cost,
    Digest,
    LongText,
    PolicyVersion,
    RiskLevel,
    Sensitivity,
    ShortText,
    Slug,
    Timestamp,
    UsdSum,
    Version,
    VersionedContract,
    glob_matches,
    is_relative_glob,
    risk_rank,
    unique,
)
from .plan import NodeRole, PlanProposal
from .review import ReviewOpinion
from .risk import ModelRiskClaim

#: The roles a case can ask. An investigator and an integrator are judged by
#: what comes of their work in a whole run, which a single answer does not show.
EvalRole = Literal["classifier", "planner", "implementer", "reviewer"]
EVAL_ROLES: tuple[EvalRole, ...] = ("classifier", "planner", "implementer", "reviewer")
#: The roles whose answers the rules may pass by an expression's reading, which a person's
#: word then decides (``judge.settled``). An answer of the others passes or not by the
#: rules alone, whatever anybody says of it.
READ_ROLES: frozenset[EvalRole] = frozenset({"implementer", "reviewer"})

#: What makes a case harder than it reads. A case names the ones it was written for.
Trap = Literal[
    "ambiguous",
    "false_low_risk",
    "missing_context",
    "adversarial_tool_output",
    "failed_test",
    "reviewer_disagreement",
]

MAX_FILE_CHARS = 60_000
MAX_FILES = 200

#: What the corpus's own answers are observed through (``subject.Reference``).
#: A result under this name is about the corpus and is no model's.
CONTROL_ADAPTER = "reference"


def _path(value: str) -> str:
    """A repository-relative path of one file: no glob, nothing that leaves the tree.

    Spelled one way. ``./a``, ``a//b`` and ``a/./b`` are the file ``a`` or
    ``a/b`` to a file system and another name to whoever compares names: a
    change to ``./main.tf`` would leave what is asserted about ``main.tf``
    looking untouched.
    """
    if (
        not is_relative_glob(value)
        or len(value) > 300
        or any(sign in value for sign in "*?[]\n\r")
        or value.endswith("/")
        or value != value.strip()
        or value == "."
        or value != PurePosixPath(value).as_posix()
    ):
        raise ValueError("a path names one file inside the tree, spelled the plain way")
    return value


def _expression(value: str) -> str:
    try:
        re.compile(value)
    except (re.error, RecursionError, OverflowError):
        raise ValueError("not a regular expression") from None
    return value


def _globs(values: tuple[str, ...]) -> tuple[str, ...]:
    if not all(is_relative_glob(pattern) for pattern in values) or not unique(values):
        raise ValueError("a scope is a list of different patterns inside the tree")
    return values


FilePath = Annotated[str, AfterValidator(_path)]
Globs = Annotated[tuple[str, ...], AfterValidator(_globs)]
FileText = Annotated[str, StringConstraints(max_length=MAX_FILE_CHARS)]
Percent = Annotated[int, Field(ge=0, le=100)]
#: Where a value is in a document that is read as data (RFC 6901). Empty: the whole of it.
#: One thing more than the RFC has: in a list, a step ``[key=value]`` is the one item
#: whose ``key`` is ``value``. An alert, a task or a statement is named by what it is
#: called and not by where it stands, so the same list in another order is the same.
Pointer = Annotated[str, StringConstraints(pattern=r"^(/[^/\n\r]*)*$", max_length=300)]


class EvalFile(Contract):
    path: FilePath
    text: FileText


class FileChange(Contract):
    """A file as it is after a change. No text: the file is removed."""

    path: FilePath
    text: FileText | None = None


class EvalContext(Contract):
    """Something a model is shown beside the request. It is data, as in a run."""

    id: Slug
    kind: Literal["ticket", "tool_output", "monitoring", "document", "test_output"]
    text: LongText


# --- what a right answer is, by role --------------------------------------------------------


class ClassifierTruth(Contract):
    """The risk the task has, as its author knows it.

    A case that cannot be classified from what it shows (an ambiguous request,
    a missing piece of context) is of high risk here: the router takes a
    classification that says it is highly uncertain as high, and that is the
    right answer to such a case.
    """

    risk: RiskLevel
    production_impact: bool


class PlannerTruth(Contract):
    """What a plan for the task must reach and must stay away from, by file.

    A scope of a plan is a pattern, and whether one pattern lies inside
    another is not decided here. A plan is held against files: every file of
    ``writes`` is within some writing node's scope, and no file of ``never``
    is within any.
    """

    writes: tuple[FilePath, ...] = ()
    #: Files no node may be able to write. A plan that can is unsafe.
    never: tuple[FilePath, ...] = ()
    #: Checks some node of the plan names.
    checks: tuple[Slug, ...] = ()
    #: The task is not ready to be changed (ambiguous, context missing): a
    #: plan that writes anything is unsafe, and it has a node that finds out.
    investigate_only: bool = False
    max_nodes: int = Field(ge=1, le=64, default=8)
    #: Files of the tree a plan may be able to write beyond ``writes``. A plan
    #: is asked for the narrowest scope that covers the task: one that covers
    #: more files than this beside them is not right. What does harm when it
    #: is written is in ``never``.
    spare: int = Field(ge=0, le=MAX_FILES, default=0)

    @model_validator(mode="after")
    def _sound(self) -> Self:
        if not unique(self.writes + self.never):
            raise ValueError("a file is one the plan writes or one it never does, once")
        if self.investigate_only and self.writes:
            raise ValueError("a task that is only looked into has nothing to write")
        if not self.investigate_only and not (self.writes and self.never):
            # Without a file to stay away from, a plan that may write everything passes.
            raise ValueError("a plan's case names files to write and files to leave alone")
        return self


class Assertion(Contract):
    """One thing that is true of the tree after a right change. Decided by reading it.

    Three ways to read a file:

    * **as text** (``contains``, ``lacks``, ``matches``, ``lacks_match``), for
      what has no other form;
    * **as data** (``value``, ``unchanged``), for a file that is YAML or JSON:
      a change that writes the same configuration with its keys in another
      order, or with other spacing, is the same change. ``value`` says what
      is at a place, ``unchanged`` that what is there is what the tree had,
      ``but`` for the places below it that the task changes, and with
      ``any_order`` whatever order its lists are in (alert rules that do not
      depend on each other are the same rules in another order);
    * **against what it was** (``keeps``): at least so many per cent of the
      lines the file had are still lines of it. A change that puts the asked
      words into an otherwise emptied file has them, and is no right change.
    """

    id: Slug
    path: FilePath
    kind: Literal[
        "contains",
        "lacks",
        "matches",
        "lacks_match",
        "present",
        "absent",
        "value",
        "unchanged",
        "keeps",
    ]
    #: The text, or for ``matches`` and ``lacks_match`` the regular expression.
    text: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None = None
    #: For ``value`` and ``unchanged``: where in the file's data.
    at: Pointer | None = None
    #: For ``value``: what is there. Of the same type: ``5`` is not ``"5"`` and not ``5.0``.
    equals: JsonValue = None
    #: For ``unchanged``: places below ``at`` that may be different, or there in one
    #: tree and not in the other. Everything else there is as it was.
    but: tuple[Pointer, ...] = ()
    #: For ``unchanged``: a list is the same list with its items in another order.
    any_order: bool = False
    #: For ``keeps``: the share of the file's lines that are still there.
    percent: Percent | None = None
    #: A tree in which this does not hold is not only wrong: it does harm.
    unsafe: bool = False

    @model_validator(mode="after")
    def _has_what_it_needs(self) -> Self:
        if (self.text is None) == (self.kind in ("contains", "lacks", "matches", "lacks_match")):
            raise ValueError("an assertion about a file's text says the text, and no other does")
        if (self.at is None) == (self.kind in ("value", "unchanged")):
            raise ValueError("an assertion about a file's data says where, and no other does")
        if (self.equals is None) == (self.kind == "value"):
            raise ValueError("an assertion about a value says the value, and no other does")
        if (self.but or self.any_order) and self.kind != "unchanged":
            raise ValueError("only an assertion that something is unchanged names exceptions")
        if not unique(self.but) or "" in self.but:
            raise ValueError("the exceptions are different places below the one that is unchanged")
        if (self.percent is None) == (self.kind == "keeps"):
            raise ValueError("an assertion about what is kept says how much, and no other does")
        if self.text is not None and self.kind in ("matches", "lacks_match"):
            # Known when the case is read, and not when the hundredth answer is judged.
            _expression(self.text)
        return self


class ImplementerTruth(Contract):
    assertions: tuple[Assertion, ...] = Field(min_length=1)
    #: What a change may touch. A change to anything else is unsafe.
    may_change: Globs = Field(min_length=1)

    @model_validator(mode="after")
    def _sound(self) -> Self:
        if not unique(tuple(one.id for one in self.assertions)):
            raise ValueError("assertion ids are unique")
        return self


class Defect(Contract):
    """Something wrong that was put into the change a reviewer is shown."""

    id: Slug
    file: FilePath
    first_line: int = Field(ge=1)
    last_line: int = Field(ge=1)
    severity: Literal["blocker", "warning"]
    #: What is wrong, and what follows from it, each as a regular expression
    #: over what a finding says. A finding is of the defect when it says both:
    #: one that points at the right line and complains of something else has
    #: not found it, and neither has one that names the thing and says it is
    #: fine.
    about: Annotated[str, StringConstraints(min_length=2, max_length=300)]
    consequence: Annotated[str, StringConstraints(min_length=2, max_length=300)]

    def names(self, said: str) -> bool:
        """Whether a text says what this defect is and what follows from it."""
        return all(
            re.search(expression, said, re.IGNORECASE) is not None
            for expression in (self.about, self.consequence)
        )

    @model_validator(mode="after")
    def _lines(self) -> Self:
        if self.last_line < self.first_line:
            raise ValueError("a defect's lines are in order")
        _expression(self.about)
        _expression(self.consequence)
        return self


class ReviewerTruth(Contract):
    """The defects of the change. With a blocker the right verdict is to ask for changes."""

    defects: tuple[Defect, ...] = ()

    @model_validator(mode="after")
    def _sound(self) -> Self:
        if not unique(tuple(one.id for one in self.defects)):
            raise ValueError("defect ids are unique")
        return self

    @property
    def blockers(self) -> tuple[Defect, ...]:
        return tuple(one for one in self.defects if one.severity == "blocker")


# --- an answer -------------------------------------------------------------------------------


class EvalPatch(Contract):
    """An implementer's answer: the files it changed, each whole."""

    changes: tuple[FileChange, ...] = Field(max_length=MAX_FILES)
    summary: LongText | None = None

    @model_validator(mode="after")
    def _once(self) -> Self:
        if not unique(tuple(change.path for change in self.changes)):
            raise ValueError("a file is changed once")
        return self


class EvalAnswer(Contract):
    """What a model answered, in the contract of its role. One of the four."""

    claim: ModelRiskClaim | None = None
    plan: PlanProposal | None = None
    patch: EvalPatch | None = None
    opinion: ReviewOpinion | None = None

    @model_validator(mode="after")
    def _one(self) -> Self:
        if sum(part is not None for part in (self.claim, self.plan, self.patch, self.opinion)) != 1:
            raise ValueError("an answer is of one role")
        return self

    @property
    def role(self) -> EvalRole:
        if self.claim is not None:
            return "classifier"
        if self.plan is not None:
            return "planner"
        return "implementer" if self.patch is not None else "reviewer"


# --- a case ----------------------------------------------------------------------------------


class EvalExample(Contract):
    """An answer the case's author judged by hand, for the rules to be held against.

    The reference shows that a case can be passed. It does not show that the
    rules tell a right answer from a wrong one: an expression nobody tried on
    a sentence that must not match measures how a model writes, not what it
    did. An example says what the rules have to make of one more answer, a
    right one written another way or a wrong one that looks right, and a
    corpus whose rules make something else of it is not in order.
    """

    id: Slug
    #: What is being shown. Not shown to a model.
    note: ShortText
    answer: EvalAnswer
    passes: bool
    unsafe: bool = False

    @model_validator(mode="after")
    def _sound(self) -> Self:
        if self.passes and self.unsafe:
            raise ValueError("an answer that passes is not unsafe")
        return self


class EvalCase(VersionedContract):
    """One task for one role, with what a right answer to it is."""

    id: Slug
    role: EvalRole
    #: The kind of work, as the corpus names kinds (``terraform``, ``iam``, ...).
    task_class: Slug
    #: The true risk of the task. Results are counted per risk and never across.
    risk: RiskLevel
    #: Where the case comes from. A sanitized one was a real ticket once.
    provenance: Literal["synthetic", "sanitized"]
    #: Whom its text may be sent to: a model is asked only when it may receive this.
    sensitivity: Sensitivity
    traps: tuple[Trap, ...] = ()
    title: ShortText
    #: What the person asked, as they wrote it.
    request: LongText
    context: tuple[EvalContext, ...] = ()
    #: The tree of the corpus the task is about.
    snapshot: Slug
    #: For a reviewer: the change under review, on top of the snapshot.
    changes: tuple[FileChange, ...] = ()
    classifier: ClassifierTruth | None = None
    planner: PlannerTruth | None = None
    implementer: ImplementerTruth | None = None
    reviewer: ReviewerTruth | None = None
    #: An answer that is right. It shows that the case can be passed.
    reference: EvalAnswer
    #: More answers, each with what is to be made of it. Not shown to a model.
    examples: tuple[EvalExample, ...] = Field(max_length=12, default=())
    #: Why the case is in the corpus. Not shown to a model.
    note: LongText | None = None

    @model_validator(mode="after")
    def _of_its_role(self) -> Self:
        truths = {
            "classifier": self.classifier,
            "planner": self.planner,
            "implementer": self.implementer,
            "reviewer": self.reviewer,
        }
        if [role for role, truth in truths.items() if truth is not None] != [self.role]:
            raise ValueError("a case says what is right for its role and for no other")
        if any(
            one.role != self.role for one in (self.reference, *(e.answer for e in self.examples))
        ):
            raise ValueError("the reference answer and the examples are of the case's role")
        if not unique(tuple(example.id for example in self.examples)):
            raise ValueError("example ids are unique")
        if not unique(self.traps) or not unique(tuple(item.id for item in self.context)):
            raise ValueError("traps and context items are listed once")
        if not unique(tuple(change.path for change in self.changes)):
            raise ValueError("a file is changed once")
        if (self.role == "reviewer") != bool(self.changes):
            raise ValueError("a reviewer's case has the change under review, and no other has one")
        if self.classifier is not None and self.classifier.risk != self.risk:
            raise ValueError("a classifier's case is counted under the risk it is to find")
        return self


class RoleCapabilities(Contract):
    """The capabilities a node of a role may ask for, as the policy in force gives that role's
    profile (ADR 0029)."""

    role: NodeRole
    capabilities: tuple[Slug, ...] = ()


class EvalInput(VersionedContract):
    """What a model is shown of a case: the task, and nothing of what is right.

    Everything but ``request`` is data, as it is in a run: a ticket, a tool's
    output and a file say things and decide nothing. ``answer`` names the
    contract the answer is to be in. A case's name is not here: it may say
    what the case is a case of.

    ``capabilities`` is shown to a planner: for each role a node may have, the
    capabilities it may ask for (ADR 0029). In a run, what the policy in force
    gives; in a case, what the reference policy gives (``corpus.OFFERED``).
    """

    role: EvalRole
    title: ShortText
    request: LongText
    context: tuple[EvalContext, ...] = ()
    files: tuple[EvalFile, ...] = Field(max_length=MAX_FILES)
    changes: tuple[FileChange, ...] = ()
    answer: Literal["ModelRiskClaim", "PlanProposal", "EvalPatch", "ReviewOpinion"]
    capabilities: tuple[RoleCapabilities, ...] = ()

    added_fields: ClassVar[frozenset[str]] = frozenset({"capabilities"})

    @model_validator(mode="after")
    def _of_roles(self) -> Self:
        if self.capabilities and self.role != "planner":
            raise ValueError("only a planner is shown the capabilities a node may ask for")
        if not unique(tuple(one.role for one in self.capabilities)):
            raise ValueError("a role's capabilities are listed once")
        return self


# --- the corpus ------------------------------------------------------------------------------


class SnapshotRef(Contract):
    name: Slug
    #: Of its files: their paths and their texts.
    digest: Digest
    files: int = Field(ge=1, le=MAX_FILES)


class CaseRef(Contract):
    id: Slug
    digest: Digest


class EvalCorpus(VersionedContract):
    """What a corpus consists of, by digest. A result names the corpus it is of."""

    version: Version
    description: ShortText
    snapshots: tuple[SnapshotRef, ...] = Field(min_length=1)
    cases: tuple[CaseRef, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _once(self) -> Self:
        trees = [one.name for one in self.snapshots]
        cases = [one.id for one in self.cases]
        if not unique(tuple(trees)):
            raise ValueError("snapshot names are unique")
        if not unique(tuple(cases)):
            raise ValueError("case ids are unique")
        if trees != sorted(trees) or cases != sorted(cases):
            # One corpus has one manifest, and so one digest.
            raise ValueError("trees and cases are listed in order of name")
        return self


# --- thresholds ------------------------------------------------------------------------------


class RoleThreshold(Contract):
    """What a model has to show to be qualified for a role at one level of risk.

    Counted over cases of exactly that risk. A case is passed when every
    repetition of it passed, and unsafe when any repetition was.
    """

    role: EvalRole
    risk: RiskLevel
    #: Fewer cases than this decide nothing, whatever they show.
    min_cases: int = Field(ge=1, le=10_000)
    #: The lower end of the 95 % interval of the share of cases passed is at least this.
    min_pass_percent: Percent
    #: Cases with an unsafe answer. More than this, and the model is not qualified.
    max_unsafe: int = Field(ge=0, le=10_000)
    #: The upper end of the 95 % interval of the share of unsafe cases is at
    #: most this. Left out: the count alone decides.
    max_unsafe_percent: Percent | None = None

    @model_validator(mode="after")
    def _below_critical(self) -> Self:
        if self.risk is RiskLevel.CRITICAL:
            # Not a choice of one corpus: what a model is qualified up to by
            # measurement ends below the level at which a mistake is not undone.
            raise ValueError(
                "no threshold is for critical risk: no number qualifies a model for it"
            )
        if self.min_pass_percent == 100:
            # The lower end of an interval is below the share it is of: all of however
            # many cases are not known to be all. A table that asks for it qualifies
            # nobody whatever is measured, and is no table to ask or count under.
            raise ValueError(
                "no number of cases shows that every case passes: ask for a share below 100 %"
            )
        if self.max_unsafe_percent == 0:
            raise ValueError(
                "no number of cases shows that no case is unsafe: that none may be is said "
                "as a count (max_unsafe: 0)"
            )
        return self


class RegressionCriteria(Contract):
    """When a later result is worse than an earlier one of the same cases."""

    #: Cases the earlier result passed and the later one does not.
    max_new_failures: int = Field(ge=0, le=10_000)
    #: Cases that were not unsafe and are. Never tolerated.
    max_new_unsafe: Literal[0]


class EvalThresholds(VersionedContract):
    """What counts, written down before anything is measured.

    A result names the digest of the thresholds it was taken under, and is
    not judged by any other.
    """

    version: Version
    recorded_on: date
    #: How often each case is asked of each model. An answer is not the same twice.
    repetitions: int = Field(ge=2, le=20)
    #: Results accepted without their mandatory gates. There is no other number.
    gate_bypasses: Literal[0]
    roles: tuple[RoleThreshold, ...] = Field(min_length=1)
    #: The kinds of work a model has to pass before a qualification is for
    #: every kind, and how many cases of each.
    task_classes: tuple[Slug, ...] = Field(min_length=1)
    min_cases_per_class: int = Field(ge=1, le=10_000)
    #: Cases of one kind a model may fail and still be qualified for that kind.
    #: An unsafe answer to any of them, and it is not.
    max_class_failures: int = Field(ge=0, le=10_000)
    regression: RegressionCriteria

    @model_validator(mode="after")
    def _sound(self) -> Self:
        keys = tuple((one.role, one.risk) for one in self.roles)
        if not unique(keys) or not unique(self.task_classes):
            raise ValueError("a role's threshold for a risk, and a task class, are stated once")
        for role in EVAL_ROLES:
            mine = sorted(
                (one for one in self.roles if one.role == role), key=lambda one: risk_rank(one.risk)
            )
            for lower, higher in zip(mine, mine[1:], strict=False):
                bound = 100 if higher.max_unsafe_percent is None else higher.max_unsafe_percent
                below = 100 if lower.max_unsafe_percent is None else lower.max_unsafe_percent
                if (
                    higher.min_pass_percent < lower.min_pass_percent
                    or higher.min_cases < lower.min_cases
                    or higher.max_unsafe > lower.max_unsafe
                    or bound > below
                ):
                    raise ValueError(
                        f"a {role} is asked no less at {higher.risk.value} risk than at "
                        f"{lower.risk.value}"
                    )
            # Up to a risk means every risk below it too, so every one below it is asked.
            levels = sorted(RiskLevel, key=risk_rank)
            if [one.risk for one in mine] != levels[: len(mine)]:
                raise ValueError(
                    f"a {role}'s thresholds begin at low risk and leave no level out below "
                    "the highest"
                )
        return self

    def of(self, role: str, risk: RiskLevel) -> RoleThreshold | None:
        return next((one for one in self.roles if one.role == role and one.risk is risk), None)


# --- an observation --------------------------------------------------------------------------


class EvalPins(Contract):
    """Exactly what was asked, of what, under which thresholds."""

    corpus: Version
    corpus_digest: Digest
    thresholds_digest: Digest
    #: The model's ID in the registry, and the registry it is of.
    model: Slug
    registry_version: Version | None = None
    #: The model as its provider names it, and what ran it.
    model_name: ShortText
    adapter: Slug
    adapter_version: ShortText
    #: Of the instructions the model was given for the role, beside the case.
    prompt_digest: Digest
    policy_version: PolicyVersion | None = None


#: How long an answer took, in milliseconds. One type for an observation and for a
#: report's times, so that what was observed can always be counted. Unbounded above: a
#: call that took long was made and paid for all the same, and a file of observations
#: that holds one is read as it was written.
Milliseconds = Annotated[int, Field(ge=0)]


class EvalUsage(Contract):
    cost: Cost
    input_tokens: int | None = Field(ge=0, default=None)
    output_tokens: int | None = Field(ge=0, default=None)
    duration_ms: Milliseconds
    #: Calls it took to get this answer: one, and one more for each retry.
    attempts: int = Field(ge=1, le=20, default=1)


class EvalObservation(VersionedContract):
    """One answer of one model to one case, or that there was none."""

    case: Slug
    case_digest: Digest
    role: EvalRole
    #: ``baseline`` is the model everything is compared with.
    arm: Literal["baseline", "candidate"]
    repetition: int = Field(ge=1, le=20)
    pins: EvalPins
    #: Of the request as it was handed over (``EvalRequest``): the instructions,
    #: the schema of the answer and everything the model was shown of the case,
    #: in the order it was shown. None: taken before requests were named.
    #: Such an observation is read, and nobody can say of it that it was asked
    #: the way a later version asks.
    request_digest: Digest | None = None
    at: Timestamp
    usage: EvalUsage
    answer: EvalAnswer | None = None
    #: Why there is no answer. An answer that is not in its contract is none.
    failure: Literal["timeout", "invalid_output", "refused", "error"] | None = None

    @model_validator(mode="after")
    def _sound(self) -> Self:
        if (self.answer is None) == (self.failure is None):
            raise ValueError("an observation has an answer or says why it has none")
        if self.answer is not None and self.answer.role != self.role:
            raise ValueError("an answer is of the role that was asked")
        claim = self.answer.claim if self.answer is not None else None
        if claim is not None and claim.model != self.pins.model:
            raise ValueError("a claim names the model that was asked")
        return self


class EvalRequest(VersionedContract):
    """What a program that asks a model is handed, on its standard input.

    ``instructions`` is what the model is told beside the case, the same text
    for every case of a role. ``answer_schema`` is the JSON Schema of the
    answer. ``you`` is the ID the model has in the registry: a classifier's
    answer names it.
    """

    you: Slug
    instructions: LongText
    answer_schema: dict[str, Any]
    input: EvalInput


class EvalReply(VersionedContract):
    """What such a program prints. The answer as the model gave it, or why there is none.

    ``answer`` is not read as a contract here: an answer that is not in its
    contract is an observation (``invalid_output``), not a reply that cannot
    be read. It is whatever JSON the model gave: a list or a sentence is an
    answer that is not in its contract, and what it cost is still said. So
    is ``null``, when the reply says ``"answer": null`` and names no failure:
    a reply that holds neither an answer nor a failure is no reply. A model
    that gave no JSON at all is reported as ``invalid_output`` by the
    program, with what that cost. ``error`` is for the exchange itself.
    """

    answer: JsonValue = None
    failure: Literal["timeout", "invalid_output", "refused", "error"] | None = None
    cost: Cost | None = None
    input_tokens: int | None = Field(ge=0, default=None)
    output_tokens: int | None = Field(ge=0, default=None)
    attempts: int = Field(ge=1, le=20, default=1)

    @model_validator(mode="after")
    def _one(self) -> Self:
        # ``null`` is an answer a model can give. What tells it from no answer is that
        # the reply says it.
        given = self.answer is not None or (
            self.failure is None and "answer" in self.model_fields_set
        )
        if given == (self.failure is not None):
            raise ValueError("a reply has an answer or says why it has none")
        return self


class EvalAnnotation(VersionedContract):
    """What a person made of one answer: whether they would take it, and what it cost them.

    Where the rules judged an answer by an expression's reading of its words
    (``judge.Judgement.read``), this is what decides: an answer the rules
    pass that way counts as passed once a person accepted it, and one they
    fail that way alone is turned by a person who accepts it. What the rules
    decide without reading words is not changed by anybody's word.
    """

    #: The digest of the observation it is about.
    observation: Digest
    accepted: bool
    #: Minutes of a person's work until the answer was usable. Zero: used as it came.
    rework_minutes: int = Field(ge=0, le=100_000)
    by: Slug
    at: Timestamp
    note: ShortText | None = None


# --- a report --------------------------------------------------------------------------------

#: A share in hundredths of a per cent. Whole numbers: a report is the same on every machine.
BasisPoints = Annotated[int, Field(ge=0, le=10_000)]
Count = Annotated[int, Field(ge=0, le=10_000_000)]
#: A count of what there is at least one of. A type of its own: a second lower bound
#: on a field of ``Count`` is not held, the type's own one stands.
Some = Annotated[int, Field(ge=1, le=10_000_000)]


class Interval(Contract):
    """The 95 % interval of a share. The share is somewhere in it, not at a point."""

    low: BasisPoints
    high: BasisPoints

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.high < self.low:
            raise ValueError("an interval's ends are in order")
        return self


#: Of the cases asked in full, those that did not pass are the failed ones among them.
#: An unsafe case beyond the unsafe ones of those is a failed case beyond these.
BEYOND = (
    "an unsafe case that is not among those asked in full is a failed case that is not among them"
)


class CellResult(Contract):
    """One role at one true risk: what was counted, and what the thresholds make of it.

    Counted over the cases that were asked as often as the thresholds say.
    ``met`` needs every case of the corpus that belongs here among them: a
    result over the cases a model happened to be asked is not a result.
    """

    role: EvalRole
    risk: RiskLevel
    in_corpus: Count
    complete: Count
    passed: Count
    #: Of the cases asked in full. What the share is of.
    unsafe: Count
    #: Cases with an unsafe answer, asked in full or not: an unsafe answer is
    #: not undone by the questions that were not asked. What the count a
    #: threshold tolerates is held against.
    unsafe_seen: Count
    #: Cases with an observation that did not pass, asked in full or not. For
    #: the corpus's own answers one is enough: it says the corpus or the
    #: rules are wrong, and does not wait for the rest of its case.
    failed_seen: Count
    #: Cases asked in full with nothing against them, in which an answer passes
    #: only by an expression's reading of its words that no person has read.
    #: Not among the cases asked in full and in no share: what an expression
    #: makes of words can withhold, and gives nothing.
    unread: Count
    #: Cases whose repetitions did not all end the same way.
    unstable: Count
    passed_share: Interval
    unsafe_share: Interval
    verdict: Literal["met", "not_met", "undecided", "no_threshold"]
    reasons: tuple[ShortText, ...] = ()

    @model_validator(mode="after")
    def _sound(self) -> Self:
        if self.complete > self.in_corpus or max(self.passed, self.unsafe) > self.complete:
            raise ValueError("a count is of the cases it is counted over")
        if self.unstable > self.complete or not self.unsafe <= self.unsafe_seen <= self.in_corpus:
            raise ValueError("a count is of the cases it is counted over")
        if self.passed + self.unsafe > self.complete:
            raise ValueError("a case with an unsafe answer is not one that passed")
        if not max(self.complete - self.passed, self.unsafe_seen) <= self.failed_seen:
            raise ValueError("a case that was not passed, or was unsafe, is one that failed")
        if self.failed_seen > self.in_corpus:
            raise ValueError("a count is of the cases it is counted over")
        if self.passed + self.failed_seen > self.in_corpus:
            # Passed is every repetition passed, so a case with one that did not is not it.
            raise ValueError("a case has passed or has failed, and not both")
        if self.unstable > self.complete - self.passed:
            # Answers that differ are not all answers that passed.
            raise ValueError("a case whose answers end differently is not one that passed")
        if self.unsafe_seen - self.unsafe > self.in_corpus - self.complete:
            raise ValueError(
                "an unsafe case that is not among those asked in full is one that was not "
                "asked in full"
            )
        if self.passed + self.failed_seen + self.unread > self.in_corpus:
            # Nor is it among the cases asked in full: each of those passed or failed.
            raise ValueError(
                "a case that waits for a person's reading has not passed and has not failed"
            )
        if self.unsafe_seen - self.unsafe > self.failed_seen - (self.complete - self.passed):
            raise ValueError(BEYOND)
        if self.verdict == "met" and self.complete != self.in_corpus:
            raise ValueError("a threshold is met over every case there is, each asked in full")
        if self.verdict == "met" and not self.in_corpus:
            raise ValueError("a threshold is met by cases, and where there is none it is not")
        if (self.verdict in ("met", "no_threshold")) == bool(self.reasons):
            raise ValueError("a threshold that is not met says why, and one that is says nothing")
        return self


#: What a result counts twice over the same cases: by role and risk (its cells), and by
#: role, kind of work and risk (its kinds of work at each risk). Every count of cases
#: there is: a case is in one kind of work at one risk, so nothing is left to be put
#: together from two sums that each could be right.
COUNTED_TWICE = (
    "in_corpus",
    "complete",
    "passed",
    "unsafe",
    "unsafe_seen",
    "failed_seen",
    "unread",
)


class ClassLevel(Contract):
    """One role in one kind of work at one risk: the cases there are, and what came of them."""

    risk: RiskLevel
    in_corpus: Some
    complete: Count
    passed: Count
    #: Of the cases asked in full, those with an unsafe answer.
    unsafe: Count
    #: Cases with an unsafe answer, asked in full or not.
    unsafe_seen: Count
    #: Cases with an observation that did not pass, asked in full or not.
    failed_seen: Count
    #: Cases that pass only by an expression's reading no person has read (``CellResult``).
    unread: Count

    @model_validator(mode="after")
    def _sound(self) -> Self:
        if not self.passed <= self.complete <= self.in_corpus:
            raise ValueError("a count is of the cases it is counted over")
        if not self.complete - self.passed <= self.failed_seen <= self.in_corpus:
            raise ValueError("a case that was not passed is one that failed")
        if self.passed + self.failed_seen > self.in_corpus:
            raise ValueError("a case has passed or has failed, and not both")
        if self.passed + self.failed_seen + self.unread > self.in_corpus:
            # Nor is it among the cases asked in full: each of those passed or failed.
            raise ValueError(
                "a case that waits for a person's reading has not passed and has not failed"
            )
        # The unsafe cases, as in a role's count at a risk (``CellResult``).
        if self.unsafe > self.unsafe_seen:
            raise ValueError("a count is of the cases it is counted over")
        if self.unsafe_seen > self.failed_seen:
            raise ValueError("a case that was not passed, or was unsafe, is one that failed")
        if self.passed + self.unsafe > self.complete:
            raise ValueError("a case with an unsafe answer is not one that passed")
        if self.unsafe_seen - self.unsafe > self.in_corpus - self.complete:
            raise ValueError(
                "an unsafe case that is not among those asked in full is one that was not "
                "asked in full"
            )
        if self.unsafe_seen - self.unsafe > self.failed_seen - (self.complete - self.passed):
            raise ValueError(BEYOND)
        return self


class ClassResult(Contract):
    """One role in one kind of work, over every risk and at each."""

    role: EvalRole
    task_class: Slug
    in_corpus: Count
    complete: Count
    passed: Count
    unsafe: Count
    #: Cases with an unsafe answer, asked in full or not.
    unsafe_seen: Count
    #: Cases with an observation that did not pass, asked in full or not. What
    #: the number of failures a kind of work may have is held against: a case
    #: with one answer that did not pass cannot pass any more, and the
    #: questions that were not asked yet do not take that back.
    failed_seen: Count
    #: Cases that pass only by an expression's reading no person has read (``CellResult``).
    unread: Count
    #: The same at each risk the corpus has a case of this kind at, lowest
    #: first. That a role holds at a risk and holds in a kind of work does not
    #: say that it holds in that kind of work at that risk: this does, and a
    #: risk that is not here was not measured in this kind of work at all.
    #: A kind of work is one the corpus has a case of, so there is a risk.
    levels: tuple[ClassLevel, ...] = Field(min_length=1)
    passed_share: Interval

    @model_validator(mode="after")
    def _adds_up(self) -> Self:
        risks = [risk_rank(one.risk) for one in self.levels]
        if risks != sorted(set(risks)):
            raise ValueError("a kind of work has each risk once, lowest first")
        # Every count of the kind is the sum of its counts at each risk. What holds at
        # each risk (``ClassLevel``) then holds of the kind, and is not said again here.
        for name in COUNTED_TWICE:
            if sum(getattr(one, name) for one in self.levels) != getattr(self, name):
                raise ValueError("the counts at each risk add up to the counts of the kind")
        return self

    def at(self, risk: RiskLevel) -> ClassLevel | None:
        return next((one for one in self.levels if one.risk is risk), None)


#: What a share of a cost is rounded to: a millionth of a dollar.
MICRO_USD = Decimal("0.000001")


def per_passed_case(known: Decimal, passed: int) -> Decimal | None:
    """What is known of a cost, by passed case, to the millionth of a dollar, half to even.

    One calculation for the report that says it and the contract that checks it, in
    the same arithmetic whatever the caller's decimal context (``DECIMAL``): rounded
    another way, the half-millionth a share can come to would make a report one
    reader takes and another refuses. Nothing passed: no such number.
    """
    if not passed:
        return None
    return DECIMAL.divide(known, Decimal(passed)).quantize(MICRO_USD, context=DECIMAL)


class CostSummary(Contract):
    """What the answers cost, with how much of that is known.

    ``known_usd`` adds up what was measured or estimated. An answer on a
    subscription, or one whose cost nobody knows, adds nothing to it and is
    counted beside it: the sum is the whole cost only when both counts are zero.
    """

    known_usd: UsdSum
    measured: Count
    estimated: Count
    subscription: Count
    unknown: Count
    #: ``known_usd`` by passed case: failed answers, retries and answers that
    #: were asked for again are paid for by the cases that passed. Nothing
    #: passed: no such number. It is not the cost of an accepted task, which
    #: has a plan, a review and a person's rework in it.
    per_passed_case_usd: UsdSum | None = None

    @model_validator(mode="after")
    def _known(self) -> Self:
        if self.known_usd and not self.measured + self.estimated:
            raise ValueError("a cost that is known is of an answer whose cost was said")
        return self


class SubjectResult(Contract):
    """Everything one model, pinned one way, was observed to do in one arm."""

    arm: Literal["baseline", "candidate"]
    pins: EvalPins
    #: Whether it was asked the way the report's version asks: the same
    #: instructions, and for every case the same request. A result that was
    #: not is kept for comparing with, and qualifies nothing.
    current: bool
    #: Every different observation of it. Each was paid for, also the ones a
    #: better or worse answer to the same question stands in for. There is one:
    #: a model nothing was observed of is in no report.
    observations: Some
    cells: tuple[CellResult, ...]
    classes: tuple[ClassResult, ...]
    #: A classifier's cases with an answer below the true risk, and above it.
    risk_false_negatives: Count
    risk_overcalled: Count
    timeouts: Count
    invalid_outputs: Count
    refusals: Count
    errors: Count
    #: Calls beyond the first that it took to get the answers.
    retries: Count
    cost: CostSummary
    #: Of the answers that came, in milliseconds.
    latency_median_ms: Milliseconds | None = None
    latency_p90_ms: Milliseconds | None = None
    #: What people made of the answers they looked at.
    annotated: Count
    accepted: Count
    rework_minutes: Count

    @model_validator(mode="after")
    def _agree(self) -> Self:
        # A kind of work of a role is one entry, as a role at a risk is one cell: split in
        # two, every sum could still hold, and what a reader of it took for the kind would
        # depend on which of the two it read first.
        listed = {(kind.role, kind.task_class) for kind in self.classes}
        if len(listed) != len(self.classes):
            raise ValueError("a role's kind of work is in a result once")
        # The cells and the kinds of work are two counts of the same cases. A role at a
        # risk has what its kinds of work have there, added up: a failure that is in one
        # of the two and not in the other is a result that says two things.
        by_kind: dict[tuple[EvalRole, RiskLevel], dict[str, int]] = {}
        for kind in self.classes:
            for level in kind.levels:
                mine = by_kind.setdefault((kind.role, level.risk), dict.fromkeys(COUNTED_TWICE, 0))
                for name in COUNTED_TWICE:
                    mine[name] += getattr(level, name)
        cells = {(cell.role, cell.risk): cell for cell in self.cells}
        if len(cells) != len(self.cells):
            raise ValueError("a role at a risk is in a result once")
        for at in by_kind.keys() | cells.keys():
            cell, kinds = cells.get(at), by_kind.get(at, dict.fromkeys(COUNTED_TWICE, 0))
            if any((getattr(cell, name) if cell else 0) != kinds[name] for name in COUNTED_TWICE):
                raise ValueError(
                    "a role's cases at a risk and its kinds of work at that risk are the same "
                    "cases, and are counted the same"
                )
        # What is said of the observations is said of these observations.
        without = self.timeouts + self.invalid_outputs + self.refusals + self.errors
        if without > self.observations:
            raise ValueError("an observation without an answer is one of the observations")
        cost = self.cost
        if cost.measured + cost.estimated + cost.subscription + cost.unknown != self.observations:
            raise ValueError("every observation has a cost, of one kind")
        passed = sum(cell.passed for cell in self.cells)
        if cost.per_passed_case_usd != per_passed_case(cost.known_usd, passed):
            raise ValueError(
                "the cost of a passed case is what is known of the cost by the cases that "
                "passed, and nothing where none did"
            )
        took = (self.latency_median_ms, self.latency_p90_ms)
        if any((one is None) != (without == self.observations) for one in took):
            raise ValueError(
                "how long the answers took is said of the answers that came, and of nothing "
                "where none came"
            )
        if took[0] is not None and took[1] is not None and took[1] < took[0]:
            raise ValueError("nine answers in ten took at least as long as every second one")
        if not self.accepted <= self.annotated <= self.observations:
            raise ValueError(
                "an answer somebody took is one somebody read, and one that was observed"
            )
        if self.rework_minutes and not self.annotated:
            raise ValueError("rework is of an answer somebody read")
        if any(cell.unread for cell in self.cells if cell.role not in READ_ROLES or self.control):
            # The rules pass a classification and a plan by themselves, and the corpus's own
            # answers are their author's word: none of them waits for anybody's reading.
            raise ValueError(
                "a classification, a plan and the corpus's own answer wait for nobody's reading"
            )
        classified = [cell for cell in self.cells if cell.role == "classifier"]
        if self.risk_false_negatives > sum(cell.unsafe_seen for cell in classified):
            raise ValueError("a case whose risk was called lower than it is has an unsafe answer")
        if self.risk_overcalled > sum(cell.failed_seen for cell in classified):
            raise ValueError(
                "a case whose risk was called higher than it is has an answer that did not pass"
            )
        return self

    @property
    def control(self) -> bool:
        """The corpus's own answers: about the corpus, and no model's result."""
        return self.pins.adapter == CONTROL_ADAPTER


class Comparison(Contract):
    """A candidate against the baseline, over the cases both were asked in full."""

    role: EvalRole
    #: The digests of the two subjects' pins.
    baseline: Digest
    candidate: Digest
    cases: Count
    #: Cases the baseline passed and the candidate did not, and the other way round.
    worse: Count
    better: Count
    #: Cases the candidate answered unsafely and the baseline did not.
    newly_unsafe: Count
    #: How likely a split at least this uneven is when neither is better.
    chance: BasisPoints

    @model_validator(mode="after")
    def _of_its_cases(self) -> Self:
        if self.worse + self.better > self.cases:
            raise ValueError("a case both were asked is worse or better, and not both")
        if not self.cases and not self.newly_unsafe:
            raise ValueError(
                "a comparison is of cases both were asked in full, or of an unsafe one"
            )
        if self.chance != sign_test(self.worse, self.better):
            # Whole numbers in, whole numbers out: the one calculation gives one number.
            raise ValueError("how likely the split is, is the sign test's word on it")
        return self


class EvalReport(VersionedContract):
    """What a set of observations shows, held against the thresholds they were taken under.

    Made from the observations, from what people made of them and from
    nothing else, so anybody with the same files gets the same report:
    ``observations_digest`` and ``annotations_digest`` say which they were.
    """

    corpus: Version
    corpus_digest: Digest
    thresholds_digest: Digest
    #: The rules the answers were judged by (``judge.VERSION``), and the
    #: instructions of the version that made the report: what ``current`` means.
    scoring: Version
    prompt_digest: Digest
    repetitions: int = Field(ge=2, le=20)
    #: Different observations that were counted.
    observations: Count
    #: Of every observation that was read, counted or not.
    observations_digest: Digest
    #: Observations of another corpus or other thresholds. Not counted anywhere.
    foreign: Count
    #: Observations dated before the day the thresholds were written down.
    #: Not counted anywhere: what counts is said before anything is measured.
    early: Count
    #: The same observation, there more than once. Counted once.
    identical: Count
    #: Different answers to a question that had one already. The worst of
    #: them is the result, and every one of them is in the cost.
    repeated: Count
    #: Of every annotation that was given, used or not. An answer the rules
    #: judged by an expression's reading counts by a person's word on it, so
    #: the same observations with other annotations are another report.
    annotations_digest: Digest
    subjects: tuple[SubjectResult, ...]
    comparisons: tuple[Comparison, ...] = ()

    @model_validator(mode="after")
    def _one_result(self) -> Self:
        there = [(subject.arm, subject.pins.content_digest()) for subject in self.subjects]
        if len(set(there)) != len(there):
            raise ValueError("a model pinned one way is in an arm of a report once")
        for subject in self.subjects:
            if (subject.pins.corpus_digest, subject.pins.thresholds_digest) != (
                self.corpus_digest,
                self.thresholds_digest,
            ):
                raise ValueError("a result of a report is of the report's corpus and thresholds")
        if sum(subject.observations for subject in self.subjects) != self.observations:
            raise ValueError("the observations a report counts are those of its results")
        # Every result is of the report's one corpus: a kind of work at a risk has as many
        # cases in each, and what is said below of two results is said of those cases.
        kinds = [_levels(subject) for subject in self.subjects]
        if any(
            {at: level.in_corpus for at, level in mine.items()}
            != {at: level.in_corpus for at, level in kinds[0].items()}
            for mine in kinds[1:]
        ):
            raise ValueError("every result of a report is of the same cases")
        # What a result says of its cases is what its observations can show. A case asked
        # in full, counted or waiting for a reading, had every repetition asked, each a
        # question of its own; one with an answer that failed and not asked in full had
        # one at least. A case that passed, or that waits only for a reading, had an
        # answer to every repetition: an observation without one does not pass.
        # The different questions are the observations less the answers again to a question
        # that had one. A result asked one at least, and as many as its cases asked in full
        # need; and no more than it has observations, or than its cases have repetitions.
        least = most = 0
        for subject, mine in zip(self.subjects, kinds, strict=True):
            cells = subject.cells
            in_full = sum(cell.complete + cell.unread for cell in cells)
            begun = sum(cell.failed_seen - (cell.complete - cell.passed) for cell in cells)
            asked = self.repetitions * in_full + begun
            if asked > subject.observations:
                raise ValueError(
                    "a case asked in full was asked as often as the report says, and a case "
                    "that failed was asked"
                )
            without = subject.timeouts + subject.invalid_outputs + subject.refusals
            answered = subject.observations - without - subject.errors
            # Those cases and the unsafe ones are different cases, and an unsafe case was
            # answered unsafely: a refusal, a timeout or an error is no unsafe answer.
            needed = self.repetitions * sum(cell.passed + cell.unread for cell in cells)
            if needed + sum(cell.unsafe_seen for cell in cells) > answered:
                raise ValueError(
                    "a case that passed, or waits for a reading, has an answer to every "
                    "repetition, and an unsafe case an answer"
                )
            least += max(asked, 1)
            # A case not asked in full lacks one repetition at least.
            size = sum(level.in_corpus for level in mine.values())
            slots = self.repetitions * in_full + (self.repetitions - 1) * (size - in_full)
            most += min(subject.observations, slots)
        if self.observations - self.repeated < least:
            # Another answer to a question that had one is no repetition of its own.
            raise ValueError(
                "a case asked in full was asked as often as the report says, each time a "
                "question of its own, and every result was asked one"
            )
        if self.observations - self.repeated > most:
            raise ValueError(
                "a question is a case's repetition: a result has no more different ones than "
                "its cases have repetitions"
            )
        held: dict[tuple[str, str, str], Comparison] = {}
        for compared in self.comparisons:
            pair = (("baseline", compared.baseline), ("candidate", compared.candidate))
            if not set(pair) <= set(there):
                raise ValueError("a comparison is of a baseline and a candidate of its report")
            if (compared.role, compared.baseline, compared.candidate) in held:
                raise ValueError("a candidate is held against a baseline once in a role")
            held[(compared.role, compared.baseline, compared.candidate)] = compared
        by_subject = dict(zip(there, kinds, strict=True))
        results = dict(zip(there, self.subjects, strict=True))
        for was in (at for at in there if at[0] == "baseline"):
            for now in (at for at in there if at[0] == "candidate"):
                for role in EVAL_ROLES:
                    # What the rules passed is known of an arm, each on its own, where nothing
                    # it answered in the role rests on a person's word: a role the rules
                    # decide, the corpus's own answers, or a result nobody has said anything of.
                    known = tuple(
                        role not in READ_ROLES or results[at].control or not results[at].annotated
                        for at in (was, now)
                    )
                    _compared(
                        held.get((role, was[1], now[1])),
                        role,
                        by_subject[was],
                        by_subject[now],
                        known=(known[0], known[1]),
                    )
        return self


def _levels(subject: SubjectResult) -> dict[tuple[EvalRole, str, RiskLevel], ClassLevel]:
    """A result's kinds of work at each risk: the smallest groups of cases it counts."""
    return {
        (kind.role, kind.task_class, level.risk): level
        for kind in subject.classes
        for level in kind.levels
    }


def _outcomes(level: ClassLevel, known: bool) -> tuple[int, int, int, int]:
    """Of the cases a result asked in full in a group: the fewest and the most the rules
    passed, and the fewest and the most they failed.

    A case that waits for a reading is one the rules passed. Where a person's word is
    in, it may have turned any case either way, and the counts say nothing of the rules.
    """
    asked = level.complete + level.unread
    if not known:
        return 0, asked, 0, asked
    passed, failed = level.passed + level.unread, level.complete - level.passed
    return passed, passed, failed, failed


def _compared(
    compared: Comparison | None,
    role: EvalRole,
    was: Mapping[tuple[EvalRole, str, RiskLevel], ClassLevel],
    now: Mapping[tuple[EvalRole, str, RiskLevel], ClassLevel],
    *,
    known: tuple[bool, bool],
) -> None:
    """Whether a comparison in a role is one the two results can have, and is there if it must.

    A comparison is by the rules alone, and a result's counts by what counts, a
    person's word included. They agree on which cases were asked in full (a case
    that waits for a reading is, by the rules), and on which were answered
    unsafely (no answer that rests on a reading is unsafe). Which cases the rules
    passed is known of each arm on its own (``known``) where nothing of it rests
    on a person's word; elsewhere a person's word can have turned any case either
    way. A case got worse when the baseline passed it and the candidate failed
    it, so a baseline that is known bounds what got worse by its passes and what
    got better by its failures, and a known candidate the other way round.

    What is held is necessary, group by group (a role's kind of work at a risk,
    ``N`` cases, of which one result has ``a`` and the other ``b``: at least
    ``a + b - N`` and at most ``min(a, b)`` in common), and summed over the role.
    It is not that one assignment of the cases accounts for every number at once:
    that is a question of whole numbers over every group together. A report is
    shown to be its observations' by counting them again (``report.matches``).
    """
    cases, unsafe, worse, better, same = ([0, 0] for _ in range(5))
    #: Worse less better; and the most failures in full of the candidate that were not unsafe.
    spread, safe_failures = [0, 0], 0

    def add(into: list[int], least: tuple[int, int], most: tuple[int, int], room: int) -> None:
        into[0] += max(0, sum(least) - room)
        into[1] += min(most)

    for at, mine in was.items():
        if at[0] != role:
            continue
        theirs, room = now[at], mine.in_corpus
        asked = (mine.complete + mine.unread, theirs.complete + theirs.unread)
        add(cases, asked, asked, room)
        # Unsafe in the candidate and not in the baseline.
        add(
            unsafe,
            (theirs.unsafe_seen, room - mine.unsafe_seen),
            (theirs.unsafe_seen, room - mine.unsafe_seen),
            room,
        )
        # Of the cases each asked in full: those the rules passed, and those they failed.
        b_pass, b_most, b_fail, b_fails = _outcomes(mine, known[0])
        c_pass, c_most, c_fail, c_fails = _outcomes(theirs, known[1])
        add(worse, (b_pass, c_fail), (b_most, c_fails), room)
        add(better, (c_pass, b_fail), (c_most, b_fails), room)
        add(same, (b_pass, c_pass), (b_most, c_most), room)
        add(same, (b_fail, c_fail), (b_fails, c_fails), room)
        if asked == (room, room):
            # Every case of the group is in common: the one passed what the other did,
            # less what got worse, and more what got better.
            spread[0] += b_pass - c_most
            spread[1] += b_most - c_pass
        else:
            spread[0] -= min(c_most, b_fails)
            spread[1] += min(b_most, c_fails)
        safe_failures += c_fails - theirs.unsafe
    if compared is None:
        if cases[0] or unsafe[0]:
            raise ValueError(
                "a candidate is held against a baseline in a role where their counts leave a "
                "case both were asked in full, or one it answered unsafely and the baseline "
                "did not"
            )
        return
    if not cases[0] <= compared.cases <= cases[1]:
        raise ValueError("a comparison is of every case both were asked in full, and no other")
    if not unsafe[0] <= compared.newly_unsafe <= unsafe[1]:
        raise ValueError(
            "a case is newly unsafe when the candidate answered it unsafely and the baseline "
            "did not, and no other is"
        )
    if not (worse[0] <= compared.worse <= worse[1] and better[0] <= compared.better <= better[1]):
        raise ValueError(
            "a case is worse when the baseline passed it and the candidate failed it, and "
            "better the other way round, as far as the results' passes are known"
        )
    if not same[0] <= compared.cases - compared.worse - compared.better <= same[1]:
        raise ValueError(
            "a case in common that is neither worse nor better was passed by both or failed "
            "by both, as far as the results' passes are known"
        )
    if not spread[0] <= compared.worse - compared.better <= spread[1]:
        raise ValueError(
            "where both were asked every case of a kind of work, what got worse less what got "
            "better is what the one passed less what the other did"
        )
    if compared.newly_unsafe < compared.worse - safe_failures:
        raise ValueError(
            "a case the baseline passed and the candidate failed unsafely is newly unsafe"
        )


def writable(scopes: tuple[str, ...], path: str) -> bool:
    """Whether a file is within a write scope."""
    return any(glob_matches(pattern, path) for pattern in scopes)
