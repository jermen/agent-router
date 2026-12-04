"""Building blocks shared by every v1 contract.

Contracts are closed: unknown fields are rejected, so a document can never carry
authority the router did not define (a caller-supplied ``principal``, an
``approved`` flag in model output, ...). They are also immutable once parsed.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from fnmatch import fnmatchcase
from pathlib import PurePosixPath
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

CONTRACT_VERSION = "1"


class Contract(BaseModel):
    """Closed, immutable, strictly typed document."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    @classmethod
    def parse(cls, document: Any) -> Self:
        """Validate a decoded JSON/YAML document.

        Validation always goes through JSON so that strict typing applies to the
        wire form (enums and timestamps as strings) regardless of the source.
        """
        text = document if isinstance(document, str | bytes) else json.dumps(document, default=str)
        return cls.model_validate_json(text)

    def canonical_json(self, *, exclude: set[str] | None = None) -> str:
        """Stable serialization used for digests and fingerprints."""
        data = self.model_dump(mode="json", exclude=exclude)
        return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def content_digest(self, *, exclude: set[str] | None = None) -> str:
        payload = self.canonical_json(exclude=exclude).encode()
        return "sha256:" + hashlib.sha256(payload).hexdigest()


def text_digest(text: str) -> str:
    """The digest of a piece of text as a model is given it."""
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


class VersionedContract(Contract):
    """Top-level document: carries the contract major version it was written for."""

    contract_version: Literal["1"]


# --- identifiers -----------------------------------------------------------------------------

Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")]
RunId = Annotated[str, StringConstraints(pattern=r"^run_[0-9a-f]{32}$")]
AgentRunId = Annotated[str, StringConstraints(pattern=r"^arun_[0-9a-f]{32}$")]
PlanId = Annotated[str, StringConstraints(pattern=r"^plan_[0-9a-f]{32}$")]
ArtifactId = Annotated[str, StringConstraints(pattern=r"^art_[0-9a-f]{32}$")]
ReviewId = Annotated[str, StringConstraints(pattern=r"^rev_[0-9a-f]{32}$")]
EvidenceId = Annotated[str, StringConstraints(pattern=r"^ev_[0-9a-f]{32}$")]
AssessmentId = Annotated[str, StringConstraints(pattern=r"^risk_[0-9a-f]{32}$")]

# Git object name (SHA-1 or SHA-256 repository) and content digest.
Revision = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}([0-9a-f]{24})?$")]
Digest = Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]

IdempotencyKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:-]{8,128}$")]
JiraKey = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9]{1,15}-[1-9][0-9]{0,8}$")]
ShortText = Annotated[str, StringConstraints(min_length=1, max_length=500)]
LongText = Annotated[str, StringConstraints(min_length=1, max_length=20_000)]
Version = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")]
_VERSION = r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}"
#: The policy a decision was made under: ``<trusted version>/<project version>``,
#: the pair a run pinned when it was accepted. Once a later version of the
#: trusted policy has taken something from a running run, the policy it goes on
#: under is another one and is named with that version as a third part:
#: ``<trusted>/<project>/<restricting trusted>``. A slash cannot occur in a
#: version, so the parts read back unambiguously, and one name is one policy.
PolicyVersion = Annotated[str, StringConstraints(pattern=rf"^{_VERSION}/{_VERSION}(/{_VERSION})?$")]


def accepted_part(policy_version: str) -> str:
    """The pair of a policy version that a run's pins name: ``<trusted>/<project>``."""
    return "/".join(policy_version.split("/")[:2])


def restricting_part(policy_version: str) -> str | None:
    """The later trusted policy version a policy version names, if it names one."""
    parts = policy_version.split("/")
    return parts[2] if len(parts) > 2 else None


# A reference to a secret held elsewhere. A secret value itself never validates.
CredentialRef = Annotated[
    str, StringConstraints(pattern=r"^(env|file|vault|keyring|native):[A-Za-z0-9_./#@:-]{1,200}$")
]


def utc(moment: datetime) -> datetime:
    """A moment as the same instant, in UTC.

    One instant has one wire form. Digests and fingerprints are taken over the
    serialized document, so two records that say the same moment with
    different offsets must serialize equally: a dispatch record that comes
    back as ``11:00+01:00`` is the record that left as ``10:00Z``. It also
    makes every comparison one of instants. Two datetimes of one zone are
    compared by their wall clocks, and a wall clock goes back once a year.
    """
    if moment.utcoffset() is None:
        raise ValueError("a moment states its offset from UTC")
    try:
        return moment.astimezone(UTC)
    except OverflowError:
        # The first and the last hours of the calendar, said in a zone that
        # puts them outside it in UTC.
        raise ValueError("the moment is outside the calendar in UTC") from None


Timestamp = Annotated[AwareDatetime, AfterValidator(utc)]


def _canonical_usd(amount: Decimal) -> Decimal:
    """One amount, one wire form: no exponent, no trailing zeros ("1.00" and 1.0 are "1").

    Digests and request fingerprints are taken over the serialized document, so
    equal amounts must serialize equally.
    """
    if amount == 0:
        return Decimal(0)  # zero has one spelling, whatever its sign or exponent
    return Decimal(format(amount.normalize(), "f"))


Usd = Annotated[
    Decimal, Field(ge=0, max_digits=12, decimal_places=6), AfterValidator(_canonical_usd)
]
#: Hard bound on the dispatches of one run, far above what any policy allows.
MAX_DISPATCHES = 1024
#: One dispatch reports an amount below this (``Usage``); anything larger is a sum.
SINGLE_CHARGE_LIMIT = Decimal(10) ** 6
#: An amount that may be a sum. ``MAX_DISPATCHES`` amounts below the single-charge
#: limit always fit, so what a ledger accepted it can always add up and report.
UsdSum = Annotated[
    Decimal, Field(ge=0, max_digits=18, decimal_places=6), AfterValidator(_canonical_usd)
]


# --- enumerations ----------------------------------------------------------------------------


class Mode(StrEnum):
    """Immutable for the lifetime of a run; ``plan`` never becomes ``execute``."""

    PLAN = "plan"
    EXECUTE = "execute"


class RiskLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class Complexity(StrEnum):
    TRIVIAL = "trivial"
    SIMPLE = "simple"
    MODERATE = "moderate"
    COMPLEX = "complex"


class Level(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class Sensitivity(StrEnum):
    PUBLIC = "public"
    INTERNAL = "internal"
    CONFIDENTIAL = "confidential"
    RESTRICTED = "restricted"


class Role(StrEnum):
    CLASSIFIER = "classifier"
    PLANNER = "planner"
    INVESTIGATOR = "investigator"
    IMPLEMENTER = "implementer"
    INTEGRATOR = "integrator"
    REVIEWER = "reviewer"


class UseMode(StrEnum):
    """Personal user-triggered delegation and shared/unattended execution are distinct."""

    PERSONAL_INTERACTIVE = "personal_interactive"
    UNATTENDED = "unattended"


class CheckKind(StrEnum):
    LINT = "lint"
    TEST = "test"
    TERRAFORM_VALIDATE = "terraform_validate"
    TERRAFORM_PLAN = "terraform_plan"
    ANSIBLE_CHECK = "ansible_check"
    PUPPET_VALIDATE = "puppet_validate"
    CUSTOM = "custom"


_RISK_ORDER = {level: index for index, level in enumerate(RiskLevel)}
_SENSITIVITY_ORDER = {level: index for index, level in enumerate(Sensitivity)}

#: Roles that may modify a workspace. Everything else is read-only by contract.
WRITING_ROLES = frozenset({Role.IMPLEMENTER, Role.INTEGRATOR})


def risk_rank(level: RiskLevel) -> int:
    return _RISK_ORDER[level]


def sensitivity_rank(level: Sensitivity) -> int:
    return _SENSITIVITY_ORDER[level]


def is_canonical_path(path: str) -> bool:
    """Absolute, normalized POSIX path without traversal or a trailing slash."""
    pure = PurePosixPath(path)
    return (
        pure.is_absolute() and ".." not in pure.parts and str(pure) == path and "\x00" not in path
    )


def is_relative_glob(pattern: str) -> bool:
    """Repository-relative path or glob that cannot leave the repository."""
    if not pattern or pattern.startswith(("/", "~")) or "\\" in pattern or "\x00" in pattern:
        return False
    return ".." not in PurePosixPath(pattern).parts


def glob_matches(pattern: str, path: str) -> bool:
    """Whether a repository-relative path matches a glob.

    ``*`` and ``?`` stay inside one path segment; ``**`` stands for any number of
    whole segments, including none.
    """

    def match(globs: tuple[str, ...], parts: tuple[str, ...]) -> bool:
        if not globs:
            return not parts
        if globs[0] == "**":
            return any(match(globs[1:], parts[skip:]) for skip in range(len(parts) + 1))
        return bool(parts) and fnmatchcase(parts[0], globs[0]) and match(globs[1:], parts[1:])

    return match(PurePosixPath(pattern).parts, PurePosixPath(path).parts)


def unique(values: tuple[Any, ...]) -> bool:
    return len(set(values)) == len(values)


# --- cost ------------------------------------------------------------------------------------


class Cost(Contract):
    """An amount of money together with how much is actually known about it.

    ``unknown`` and ``subscription`` carry no amount on purpose: a missing price is
    never reported as zero and a subscription has no reliable marginal price.
    """

    basis: Literal["measured", "estimated", "subscription", "unknown"]
    #: Of one dispatch, or a sum over several: the same type, so that a summary
    #: takes the cost of a dispatch as it is. The bound of a single charge is the
    #: dispatch's own rule (``Usage``).
    usd: UsdSum | None = None

    @model_validator(mode="after")
    def _amount_matches_basis(self) -> Self:
        if self.basis in ("measured", "estimated") and self.usd is None:
            raise ValueError(f"cost with basis '{self.basis}' needs an amount")
        if self.basis in ("subscription", "unknown") and self.usd is not None:
            raise ValueError(f"cost with basis '{self.basis}' must not claim an amount")
        return self
