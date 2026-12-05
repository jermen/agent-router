"""The run's risk: decided by policy code from what was found, never lowered by what a model says.

The effective risk is the highest of:

* the model's claim, when there is one;
* every floor of the policy the subject meets (``floors.matched``);
* ``high`` when there is no claim, the claim is highly uncertain, or the
  claim itself says the task touches production, cannot be undone, has a
  wide blast radius or holds data more sensitive than the context was
  labelled with: a claim is believed when it raises the risk, and only then;
* ``high`` when the context lacks what the request asks for;
* on a reassessment, the risk decided before: evidence raises a risk, and
  nothing lowers one; and ``high`` when the subject removes or replaces a
  resource (a plan's change actions, the count a Terraform plan's evidence
  gives).

A reassessment matches the floors against the subject itself: the paths a
diff changes (as Git writes them, quoted or not; a part of a diff whose paths
cannot be read meets every path floor) and the scopes a plan may write are
read from it, never only taken from the caller. It is made under the policy
in force, so it also asks again what ``assess`` asked of the request: the
floors its words meet and whether the context still holds what it asks for.
A classifier's word is used only when it is about these very bytes of this
run (``classify.Judged``). One that asked and got no claim has a missing
claim; one that asked none keeps the claim it had and says what that claim
was about (``RiskAssessment.claim_subject``).

Every function here first checks that the pin, the identity, the request
and the context are of one run (``context.bound``).

Complexity is the claim's, and ``complex`` without one. It is decided apart
from the risk and never moves it: a one-line change can be critical.

The controls (an independent review, a person's approval) are the policy's
for the level (``EffectivePolicy.controls``), as the gate reads them.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets as random
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any, Literal

from ..config.resolve import RunConfiguration
from ..contracts.base import Complexity, Level, RiskLevel, risk_rank, sensitivity_rank
from ..contracts.identity import RunIdentity
from ..contracts.risk import EffectiveRisk, ModelRiskClaim, PolicyFloor, RiskAssessment, RiskSubject
from ..contracts.task import TaskContext, TaskRequest
from .classify import Judged
from .context import bound, incomplete, subject_of, subject_shown, subject_uri
from .floors import matched, paths_in


def _highest(levels: Iterable[RiskLevel]) -> RiskLevel:
    return max(levels, key=risk_rank, default=RiskLevel.LOW)


def _trusted(run: RunConfiguration) -> tuple[str, ...]:
    """The ids of the operator's floors of the trusted policy the run was pinned to."""
    return tuple(rule.id for rule in run.snapshot.trusted.risk_floors)


def _believed(claim: ModelRiskClaim | None, context: TaskContext) -> RiskLevel:
    """The least risk a claim makes: its own level, and high when it says why it should be."""
    if claim is None:
        return RiskLevel.HIGH
    raised = (
        claim.uncertainty is Level.HIGH
        or claim.production_impact
        or claim.reversibility == "irreversible"
        or claim.blast_radius is Level.HIGH
        or sensitivity_rank(claim.data_sensitivity)
        > sensitivity_rank(context.eligibility.max_sensitivity)
    )
    return _highest((RiskLevel(claim.risk), RiskLevel.HIGH if raised else RiskLevel.LOW))


def _decided(
    run: RunConfiguration,
    *,
    run_id: str,
    subject: RiskSubject,
    claim: ModelRiskClaim | None,
    floors: tuple[PolicyFloor, ...],
    claim_subject: RiskSubject | None = None,
    least: Iterable[RiskLevel],
    complexity: Complexity,
    clock: Callable[[], datetime],
) -> RiskAssessment:
    risk = _highest((*least, *(RiskLevel(floor.min_risk) for floor in floors)))
    review, approval = run.policy.controls(risk)
    return RiskAssessment(
        contract_version="1",
        assessment_id="risk_" + random.token_hex(16),
        run_id=run_id,
        subject=subject,
        claim=claim,
        claim_subject=claim_subject,
        floors=floors,
        effective=EffectiveRisk(
            decided_by="policy",
            policy_version=run.policy.version,
            risk=risk,
            complexity=complexity,
            requires_independent_review=review,
            requires_human_approval=approval,
        ),
        assessed_at=clock(),
    )


def assess(
    run: RunConfiguration,
    identity: RunIdentity,
    context: TaskContext,
    request: TaskRequest,
    claim: ModelRiskClaim | None,
    *,
    clock: Callable[[], datetime],
) -> RiskAssessment:
    """The risk of a request, from its context, the claim and the policy as it is now.

    Floors are matched against what the run is asked to do: the requirement
    items (the person's words, the issue), their words and what they name as
    paths. What a document or a linked issue says is no part of the task.
    Raises ``ValueError`` when the pin, the identity, the request and the
    context are not of one run.
    """
    bound(run, identity, request, context)
    floors = _asked_for(run, context)
    least = [_believed(claim, context)]
    if incomplete(context, request, run):
        least.append(RiskLevel.HIGH)
    return _decided(
        run,
        run_id=context.run_id,
        subject=RiskSubject(kind="request", digest=context.request_fingerprint),
        claim=claim,
        floors=floors,
        least=least,
        complexity=Complexity(claim.complexity) if claim is not None else Complexity.COMPLEX,
        clock=clock,
    )


def _asked_for(run: RunConfiguration, context: TaskContext) -> tuple[PolicyFloor, ...]:
    """The floors the requirements meet: the person's words, the issue, what they name as paths."""
    words = "\n\n".join(item.text for item in context.items if item.purpose == "requirement")
    return matched(run.policy, _trusted(run), paths=paths_in(words), text=words)


def digest(content: bytes) -> str:
    """The digest a plan or a diff is named by, as an artifact of it is."""
    return "sha256:" + hashlib.sha256(content).hexdigest()


_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")
_QUOTED = r'"(?:\\.|[^"\\])*"'
_TWO = re.compile(rf"({_QUOTED}|[^\s\"]\S*) ({_QUOTED}|[^\s\"]\S*)")
_ESCAPED = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def _unquoted(name: str) -> str | None:
    """A path as Git writes it: as it is, or C-quoted when it holds what must be escaped."""
    if not name.startswith('"'):
        return name or None
    if len(name) < 2 or not name.endswith('"'):
        return None
    raw, out, at = name[1:-1].encode("utf-8"), bytearray(), 0
    while at < len(raw):
        if raw[at] != 0x5C:
            out.append(raw[at])
            at += 1
            continue
        code = raw[at + 1 : at + 2].decode("latin-1")
        if code in _ESCAPED:
            out.append(_ESCAPED[code])
            at += 2
        elif re.fullmatch(rb"[0-3][0-7]{2}", raw[at + 1 : at + 4]):
            out.append(int(raw[at + 1 : at + 4], 8))
            at += 4
        else:
            return None
    return out.decode("utf-8", "replace") or None


def _side(name: str | None) -> tuple[str, ...]:
    """A name as Git wrote it, read both with and without its first segment.

    Git puts a prefix before a path that the path itself cannot be told from:
    ``a/`` and ``b/``, the mnemonic ``c/``, ``i/``, ``w/`` and ``o/``, any
    one ``--src-prefix``, or none (``--no-prefix``). Both readings are
    matched, so a floor is met whichever it was: decided towards yes.
    """
    if name is None or name == "/dev/null":
        return ()
    _, slash, rest = name.partition("/")
    return (name, rest) if slash and rest else (name,)


def _header(rest: str) -> tuple[str, ...]:
    """The paths of a ``diff --git`` line, when they can be told apart."""
    pair = _TWO.fullmatch(rest)
    if pair is not None:
        return (*_side(_unquoted(pair[1])), *_side(_unquoted(pair[2])))
    # Unquoted names with spaces: only the same name twice, behind its prefixes or none,
    # can be split for certain. Every split that reads so is taken.
    found: list[str] = []
    for at, char in enumerate(rest):
        if char != " ":
            continue
        one, other = rest[:at], rest[at + 1 :]
        tail = one.partition("/")[2]
        if one == other or (tail and tail == other.partition("/")[2]):
            found += [*_side(one), *_side(other)]
    return tuple(dict.fromkeys(found))


def _changed(content: str) -> tuple[tuple[str, ...], bool]:
    """The paths a diff changes, and whether a part of it names none that could be read.

    Read as Git writes a diff: ``diff --git`` lines, ``---`` and ``+++`` lines
    outside a hunk (a name with a space ends in a tab, a name with what must be
    escaped is quoted), and ``rename``/``copy`` lines. Lines inside a hunk are
    content, counted by the hunk's header, and never read as paths.
    """
    found: dict[str, None] = {}
    unread = False
    pending = False
    old = new = 0
    for line in content.splitlines():
        if old > 0 or new > 0:
            if line.startswith("-"):
                old -= 1
            elif line.startswith("+"):
                new -= 1
            elif not line.startswith("\\"):
                old, new = old - 1, new - 1
            continue
        hunk = _HUNK.match(line)
        if hunk is not None:
            old = int(hunk[1]) if hunk[1] is not None else 1
            new = int(hunk[2]) if hunk[2] is not None else 1
            continue
        names: tuple[str | None, ...] = ()
        if line.startswith("diff --git "):
            unread = unread or pending
            names = _header(line[len("diff --git ") :])
            pending = not names
        elif line.startswith(("diff --cc ", "diff --combined ")):
            unread = unread or pending
            names = (_unquoted(line.split(" ", 2)[2]),)
            pending = not names[0]
        elif line.startswith(("--- ", "+++ ")):
            names = _side(_unquoted(line[4:].split("\t", 1)[0]))
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            names = (_unquoted(line.split(" ", 2)[2]),)
        for name in names:
            if name:
                found[name] = None
                pending = False
    unread = unread or pending or (not found and bool(content.strip()))
    return tuple(found), unread


def _scopes(document: Any) -> tuple[str, ...]:
    """The write scopes of a plan's nodes (``ProposedNode.write_scope``)."""
    nodes = document.get("nodes") if isinstance(document, dict) else None
    found: dict[str, None] = {}
    for node in nodes if isinstance(nodes, list) else ():
        scope = node.get("write_scope") if isinstance(node, dict) else None
        for glob in scope if isinstance(scope, list) else ():
            if isinstance(glob, str):
                found[glob] = None
    return tuple(found)


def _destructive(document: Any) -> int:
    """How many changes of a structured subject remove or replace something.

    A change is one with ``actions`` that holds ``delete``, as a Terraform plan
    in JSON states it (a replacement is a delete and a create), wherever it is
    in the document.
    """
    if isinstance(document, list):
        return sum(_destructive(one) for one in document)
    if not isinstance(document, dict):
        return 0
    actions = document.get("actions")
    own = int(isinstance(actions, list) and "delete" in actions)
    return own + sum(_destructive(value) for key, value in document.items() if key != "actions")


def reassess(
    run: RunConfiguration,
    identity: RunIdentity,
    request: TaskRequest,
    earlier: RiskAssessment,
    context: TaskContext,
    *,
    kind: Literal["plan", "diff"],
    content: bytes,
    paths: Iterable[str] = (),
    judged: Judged | None = None,
    unjudged: bool = False,
    destructive: int = 0,
    clock: Callable[[], datetime],
) -> RiskAssessment:
    """The risk of a run again, on a plan or a diff it produced. Never below what it was.

    The floors are matched against the subject itself: the paths a diff
    changes and the scopes a plan's nodes may write, both read from
    ``content``, and all of its text, as the gate holds the diff to them.
    ``paths`` are more paths the caller read from where the subject came from
    (a worktree's changes): they add to what the subject says, never replace
    it. Floors met before stay met, and so do the floors the request meets
    under the policy in force; a context that no longer holds what the
    request asks for is high, as it is in ``assess``.

    ``judged``: a classifier was asked about this subject (``classify.judge``).
    Raises ``ValueError`` unless it is about this run and these very bytes.
    Its claim can raise the risk; without one the claim is missing, and the
    risk is at least high. A reassessment that asked nobody keeps the earlier
    claim for complexity, as a claim about the subject it was given about.
    ``unjudged``: a classifier had to be asked about this subject and could
    not be (it could not be shown the subject): as a classifier that gave no
    claim, the risk is at least high.

    ``destructive`` is the number of resources the subject's own evidence
    says are removed or replaced (a Terraform plan's ``destructive_changes``);
    with what the subject states in its change actions, one or more is at
    least high.
    """
    if kind not in ("plan", "diff"):
        raise ValueError("a run is assessed again on a plan or a diff")
    bound(run, identity, request, context)
    if earlier.run_id != context.run_id:
        raise ValueError("the earlier assessment is of another run")
    if judged is not None and (
        judged.run_id != identity.run_id
        or subject_of(context, judged.subject) != kind
        or judged.subject.source.uri != subject_uri(context.run_id, kind, content)
        or judged.subject.text != subject_shown(content)
    ):
        raise ValueError("the classifier's word is about another subject than these bytes")
    if judged is not None and unjudged:
        raise ValueError("a subject is either judged or could not be")
    asked = judged is not None or unjudged
    claim = judged.claim if judged is not None else None
    text = content.decode("utf-8", "replace")
    try:
        document: Any = json.loads(text)
    except ValueError:
        document = None
    changed, unread = _changed(text) if kind == "diff" else ((), False)
    touched = (*changed, *paths)
    # A part of a diff whose paths cannot be read may touch anything.
    scopes = (*(_scopes(document) if kind == "plan" else ()), *(("**",) if unread else ()))
    found = (
        *_asked_for(run, context),
        *matched(run.policy, _trusted(run), paths=touched, text=text, scopes=scopes),
    )
    known = {(rule.id, revision) for rule, revision in run.policy.floors()}
    floors = {(floor.rule, floor.revision): floor for floor in earlier.floors}
    # A floor of the earlier assessment that the policy in force no longer has
    # cannot be recorded under it; the risk it made stays all the same.
    floors = {key: floor for key, floor in floors.items() if key in known}
    for floor in found:
        floors.setdefault((floor.rule, floor.revision), floor)
    least = [RiskLevel(earlier.effective.risk)]
    if incomplete(context, request, run):
        least.append(RiskLevel.HIGH)
    if asked:
        least.append(_believed(claim, context))
    if destructive or _destructive(document):
        least.append(RiskLevel.HIGH)
    subject = RiskSubject(kind=kind, digest=digest(content))
    if asked:
        stands, about = claim, None
        complexity = Complexity(claim.complexity) if claim is not None else Complexity.COMPLEX
    else:
        stands = earlier.claim
        about = (earlier.claim_subject or earlier.subject) if stands is not None else None
        complexity = Complexity(earlier.effective.complexity)
    return _decided(
        run,
        run_id=earlier.run_id,
        subject=subject,
        claim=stands,
        claim_subject=about if about != subject else None,
        floors=tuple(floors.values()),
        least=least,
        complexity=complexity,
        clock=clock,
    )


def current(run: RunConfiguration, context: TaskContext, earlier: RiskAssessment) -> bool:
    """Whether an assessment of a run still stands under the policy in force.

    It was made under this very policy (``stale``), and it has every floor the
    requirements meet under it now: a floor it does not know is a risk it was
    not decided by.
    """
    if stale(run, earlier):
        return False
    had = {(floor.rule, floor.revision) for floor in earlier.floors}
    return all((floor.rule, floor.revision) in had for floor in _asked_for(run, context))


def stale(run: RunConfiguration, earlier: RiskAssessment) -> bool:
    """Whether an assessment was made under another policy than the one in force (ADR 0009).

    The run is then assessed again, on the same subject, before anything is
    decided by its risk: a floor of the policy in force may be one the
    earlier assessment did not know.
    """
    return earlier.effective.policy_version != run.policy.version
