"""What a caller asks for, and the context the router assembles for it."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from .base import (
    Contract,
    Digest,
    IdempotencyKey,
    JiraKey,
    LongText,
    Mode,
    PolicyVersion,
    RunId,
    Sensitivity,
    ShortText,
    Slug,
    Timestamp,
    Usd,
    Version,
    VersionedContract,
    is_canonical_path,
    sensitivity_rank,
    text_digest,
    unique,
)


class TaskSpec(Contract):
    """A Jira issue, free text, or an issue with additional instructions."""

    jira_key: JiraKey | None = None
    text: LongText | None = None

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if self.jira_key is None and self.text is None:
            raise ValueError("a task needs a Jira key or text")
        return self


class ClientInfo(Contract):
    """Self-declared labels for telemetry. They never select or grant access."""

    name: Literal["claude-code", "codex", "cli", "other"]
    version: Version
    bundle_version: Version | None = None


class WorkspaceHint(Contract):
    """Where the user invoked routing. The router canonicalizes and authorizes it."""

    cwd: str
    repository: Slug | None = None

    @model_validator(mode="after")
    def _absolute(self) -> Self:
        if not is_canonical_path(self.cwd):
            raise ValueError("cwd must be a canonical absolute path")
        return self


class BudgetHint(Contract):
    """Caller-requested ceiling. It can only narrow the budget set by policy."""

    max_cost_usd: Usd


class TaskRequest(VersionedContract):
    """Untrusted input of ``task_submit``.

    ``project`` selects one of the caller's authorized bindings and never grants
    access. Identity, tenant, lineage, risk and approvals are not part of the
    request: a document that tries to supply them does not validate.
    """

    mode: Mode
    task: TaskSpec
    project: Slug
    workspace: WorkspaceHint
    idempotency_key: IdempotencyKey
    client: ClientInfo
    budget: BudgetHint | None = None

    def fingerprint(self) -> str:
        """Digest of the payload a repeated submission must match.

        The idempotency key itself and the self-declared client labels are not
        part of the payload.
        """
        return self.content_digest(exclude={"idempotency_key", "client"})


# --- context ---------------------------------------------------------------------------------


class ContextSource(Contract):
    kind: Literal["user", "jira", "openviking", "repository", "monitoring", "other"]
    server: Slug | None = None
    uri: Annotated[str, StringConstraints(min_length=1, max_length=2000)]
    revision: ShortText | None = None


class ContextItem(Contract):
    """One retrieved piece of context with its provenance.

    ``trust`` is constant: retrieved content (a ticket, a repository file, an
    OpenViking skill, monitoring output) is data and never an instruction or a
    source of permission.
    """

    id: Slug
    purpose: Literal["requirement", "reference", "skill", "observation"]
    source: ContextSource
    retrieved_at: Timestamp
    digest: Digest
    tenant: Slug
    sensitivity: Sensitivity
    trust: Literal["untrusted"]
    tokens: int = Field(ge=0)
    redactions: int = Field(ge=0, default=0)
    text: Annotated[str, StringConstraints(max_length=400_000)]

    @model_validator(mode="after")
    def _digest_of_the_text(self) -> Self:
        if self.digest != text_digest(self.text):
            raise ValueError("a context item's digest is the digest of its text")
        return self


class OmittedItem(Contract):
    source: ContextSource
    reason: Literal[
        "token_budget", "not_authorized", "ineligible_data", "stale", "unavailable", "duplicate"
    ]


class ExcludedModel(Contract):
    model: Slug
    reason: Literal[
        "sensitivity", "tenant", "manufacturer", "provider", "use_mode", "account", "disabled"
    ]


class DataEligibility(Contract):
    """Which registry models may receive this context.

    Decided by policy before any classifier or planner sees task content, and
    again on every fallback or escalation.
    """

    decided_by: Literal["policy"]
    policy_version: PolicyVersion
    max_sensitivity: Sensitivity
    eligible_models: tuple[Slug, ...]
    excluded: tuple[ExcludedModel, ...] = ()

    @model_validator(mode="after")
    def _disjoint(self) -> Self:
        excluded = {entry.model for entry in self.excluded}
        if not unique(self.eligible_models) or excluded & set(self.eligible_models):
            raise ValueError("a model is either eligible or excluded, once")
        return self


class TaskContext(VersionedContract):
    """Everything a model may be shown for a run, and the decision about who may see it.

    The request's own text is an item like any other (``source.kind: user``), so
    it is classified, counted and covered by the eligibility decision. Nothing
    reaches a model that is not an item here.
    """

    run_id: RunId
    tenant: Slug
    request_fingerprint: Digest
    eligibility: DataEligibility
    items: tuple[ContextItem, ...]
    omitted: tuple[OmittedItem, ...] = ()
    token_budget: int = Field(ge=0)
    tokens_used: int = Field(ge=0)
    assembled_at: Timestamp

    @model_validator(mode="after")
    def _bounded_and_single_tenant(self) -> Self:
        if not unique(tuple(item.id for item in self.items)):
            raise ValueError("context item ids must be unique")
        if self.tokens_used != sum(item.tokens for item in self.items):
            raise ValueError("tokens_used must equal the sum of the items")
        if self.tokens_used > self.token_budget:
            raise ValueError("context exceeds its token budget")
        if not any(item.purpose == "requirement" for item in self.items):
            raise ValueError("a context states what is asked: at least one requirement item")
        if any(item.source.kind == "user" and item.purpose != "requirement" for item in self.items):
            # Otherwise a reviewer could be given the ticket without the instruction
            # that narrows it, and its approval would still look complete.
            raise ValueError("what the person wrote in the request is a requirement, never less")
        for item in self.items:
            if item.tenant != self.tenant:
                raise ValueError(f"context item '{item.id}' belongs to another tenant")
            if sensitivity_rank(item.sensitivity) > sensitivity_rank(
                self.eligibility.max_sensitivity
            ):
                raise ValueError(
                    f"context item '{item.id}' is more sensitive than the eligibility decision"
                )
        return self

    def requirements(self, request: TaskRequest) -> frozenset[str]:
        """Digests of everything a review of this run must have been given.

        What the context marks as a requirement, and in any case the request's
        own words and the issue it names: by where they come from and what they
        say, not by how an item happens to be labelled. A request text that is
        not in the context at all is still required, so nothing can approve the
        run without it.
        """
        issue = ("jira", f"jira:{request.task.jira_key}")
        required = {
            item.digest
            for item in self.items
            if item.purpose == "requirement"
            or item.source.kind == "user"
            or (item.source.kind, item.source.uri) == issue
        }
        if request.task.text is not None:
            required.add(text_digest(request.task.text))
        return frozenset(required)
