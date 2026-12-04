"""Which of the policy's risk floors a subject meets: decided by router code, never by a model.

A floor matches by the paths a subject touches and by the words it holds.
What a model says it noticed matches nothing: a floor is applied where the
router found its paths or its words itself (ADR 0008).

* **Paths** are matched as the gate matches them (``glob_matches``). A request
  has no changed paths yet; what it names that reads as a path is matched as
  one, so a request to "fix ci/deploy.yml" meets a floor on ``ci/**`` before
  any plan exists. A floor on a file whose name has no extension
  (``Makefile``, ``**/Dockerfile``) is also met where the text names the file
  as a word: "Update the Makefile".
* **Scopes**, the globs a plan may write, meet a floor whose paths they
  overlap: some path could be matched by both (``overlaps``, which errs
  towards yes). Both are read as the gate reads them (``./ci/*.yml`` is
  ``ci/*.yml``), and compared segment by segment; two segments that are both
  wildcards are taken to meet unless what they say literally at their start
  or end disagrees. A plan that may write ``**`` meets every path floor.
* **Keywords** are matched without regard to case. One that begins with a
  letter, digit or ``_`` begins a word where it matches, and may end inside
  one: ``destroy`` matches "Destroyed" and not "indestructible", and
  ``aws_iam_`` matches ``aws_iam_role``. A floor that matches too much asks
  for a review nobody needed; one that matches too little lets a risk through.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from fnmatch import fnmatchcase
from pathlib import PurePosixPath

from ..contracts.base import glob_matches
from ..contracts.project import EffectivePolicy, RiskFloorRule
from ..contracts.risk import PolicyFloor

#: What in a text reads as a repository path: a word with a "/" or a "." in it.
_PATHLIKE = re.compile(r"(?<![\w/.~-])(?:\./)?([\w.-]+(?:/[\w.*-]+)*/?)")


_WILD = re.compile(r"[*?\[]")
#: The wildcards of one segment: a star, a question mark, a bracket class.
_TOKEN = re.compile(r"\*|\?|\[!?\]?[^\]]*\]|\[")


def _named_file(glob: str) -> str | None:
    """The bare file name a floor on one extensionless file is about, or ``None``."""
    name = glob.removeprefix("**/")
    if "/" in name or "." in name or _WILD.search(name) or not name:
        return None
    return name


def _parts(glob: str) -> tuple[str, ...]:
    """A glob's segments, as the gate's matcher reads them (``glob_matches``)."""
    return PurePosixPath(glob).parts


def _segments_meet(one: str, other: str) -> bool:
    """Whether some name could be matched by both segments. When unsure, yes."""
    wild_one, wild_other = _WILD.search(one), _WILD.search(other)
    if not wild_one and not wild_other:
        return one == other
    if not wild_one:
        return fnmatchcase(one, other)
    if not wild_other:
        return fnmatchcase(other, one)
    marks_one, marks_other = list(_TOKEN.finditer(one)), list(_TOKEN.finditer(other))
    start_one, start_other = one[: marks_one[0].start()], other[: marks_other[0].start()]
    end_one, end_other = one[marks_one[-1].end() :], other[marks_other[-1].end() :]
    return (start_one.startswith(start_other) or start_other.startswith(start_one)) and (
        end_one.endswith(end_other) or end_other.endswith(end_one)
    )


def _could_meet(one: tuple[str, ...], other: tuple[str, ...]) -> bool:
    if not one or not other:
        return all(part == "**" for part in (*one, *other))
    if one[0] != "**" and other[0] != "**":
        return _segments_meet(one[0], other[0]) and _could_meet(one[1:], other[1:])
    # From the front a "**" may take any number of segments: compare from the back.
    while one and other and one[-1] != "**" and other[-1] != "**":
        if not _segments_meet(one[-1], other[-1]):
            return False
        one, other = one[:-1], other[:-1]
    return True


def overlaps(rule: str, scope: str) -> bool:
    """Whether some path could be matched by both globs. When unsure, yes.

    Where one is a path, the other must match it. Where both are globs, they
    are compared segment by segment from the front, and from the back past a
    ``**``; they are disjoint only where two segments cannot name one thing.
    """
    if not _WILD.search(scope):
        return glob_matches(rule, scope)
    if not _WILD.search(rule):
        return glob_matches(scope, rule)
    return _could_meet(_parts(rule), _parts(scope))


def _keyword(word: str) -> re.Pattern[str]:
    start = r"(?<!\w)" if re.match(r"\w", word) else ""
    return re.compile(start + re.escape(word), re.IGNORECASE)


def paths_in(text: str) -> tuple[str, ...]:
    """What a text names that reads as a path in a repository, in the order it names them."""
    found: dict[str, None] = {}
    for match in _PATHLIKE.finditer(text):
        word = match.group(1).rstrip(".")
        if ("/" in word or "." in word) and ".." not in word.split("/"):
            found[word.rstrip("/")] = None
    return tuple(found)


def meets(
    rule: RiskFloorRule, *, paths: Iterable[str], text: str, scopes: Iterable[str] = ()
) -> bool:
    """Whether one rule matches a subject that touches ``paths``, may write ``scopes``
    and holds ``text``."""
    touched, may = tuple(paths), tuple(scopes)
    if any(glob_matches(glob, path) for glob in rule.paths for path in touched):
        return True
    if any(overlaps(glob, scope) for glob in rule.paths for scope in may):
        return True
    for glob in rule.paths:
        name = _named_file(glob)
        if name and re.search(rf"(?<![\w./-]){re.escape(name)}(?![\w-])", text):
            return True
    return any(_keyword(word).search(text) for word in rule.keywords)


def matched(
    policy: EffectivePolicy,
    trusted: Iterable[str],
    *,
    paths: Iterable[str] = (),
    text: str = "",
    scopes: Iterable[str] = (),
) -> tuple[PolicyFloor, ...]:
    """Every floor of the policy the subject meets, each as the rule and version it is.

    ``trusted`` are the ids of the floors of the trusted policy the run was
    accepted under: a floor is the operator's when it is one of them or of a
    later version of the trusted policy, and the project's otherwise.
    """
    operators = frozenset(trusted)
    touched, may = tuple(paths), tuple(scopes)
    return tuple(
        PolicyFloor(
            rule=rule.id,
            origin="trusted" if revision is not None or rule.id in operators else "project",
            revision=revision,
            min_risk=rule.min_risk,
            reason=rule.reason,
        )
        for rule, revision in policy.floors()
        if meets(rule, paths=touched, text=text, scopes=may)
    )
