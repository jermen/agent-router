"""Authoritative identity of a run.

Everything here is produced by the router from verified facts (the credential or
process binding that authenticated the caller, the trusted policy, the canonical
workspace). None of it is ever read from a request body.
"""

from __future__ import annotations

from typing import Literal, Self

from pydantic import Field, model_validator

from .base import (
    Contract,
    Digest,
    IdempotencyKey,
    Mode,
    Revision,
    RunId,
    Slug,
    Timestamp,
    Version,
    VersionedContract,
    absent,
    is_canonical_path,
)

#: Authoritative bound on delegation depth; a model cannot raise it.
MAX_LINEAGE_DEPTH = 4


class Principal(Contract):
    """Authenticated caller. ``auth`` records how the router verified it."""

    id: Slug
    tenant: Slug
    auth: Literal["local_process", "credential_binding", "oauth"]


class Lineage(Contract):
    """Parentage of a run. The root run has depth 0 and no parent."""

    root_run_id: RunId
    parent_run_id: RunId | None = None
    depth: int = Field(ge=0, le=MAX_LINEAGE_DEPTH)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if (self.depth == 0) != (self.parent_run_id is None):
            raise ValueError("lineage depth 0 has no parent and every deeper run has one")
        return self


class WorkspaceRef(Contract):
    """Canonical workspace and the base revision a run is pinned to."""

    repository: Slug
    root: str
    base_revision: Revision

    @model_validator(mode="after")
    def _canonical(self) -> Self:
        if not is_canonical_path(self.root):
            raise ValueError("workspace root must be a canonical absolute path")
        return self


class ConfigVersions(Contract):
    """Versions of everything that shaped the run's effective policy."""

    router: Version
    registry: Version
    trusted_policy: Version
    project_config: Version
    project_policy: Version
    client_bundle: Version | None = None


class RunIdentity(VersionedContract):
    run_id: RunId
    principal: Principal
    project: Slug
    #: For a run of the default project under a checkout's own project documents
    #: (ADR 0024): the project they name, which a request may name to select the
    #: run. ``None``: no such documents, and not written.
    documents_of: Slug | None = Field(default=None, exclude_if=absent)
    workspace: WorkspaceRef
    mode: Mode
    config_versions: ConfigVersions
    request_fingerprint: Digest
    idempotency_key: IdempotencyKey
    lineage: Lineage
    created_at: Timestamp

    def selected_by(self, asked: str | None) -> bool:
        """Whether a request that names ``asked`` asked for this run: it named the run's
        project, or the project its documents name, or none and left it to the router."""
        return asked is None or asked in (self.project, self.documents_of)

    @model_validator(mode="after")
    def _lineage_matches_run(self) -> Self:
        is_root = self.lineage.root_run_id == self.run_id
        if is_root != (self.lineage.depth == 0):
            raise ValueError("only the root run is its own lineage root")
        if self.lineage.parent_run_id == self.run_id:
            raise ValueError("a run cannot be its own parent")
        return self
