"""The operator's three documents, loaded together and checked against each other.

Each document is valid on its own terms when its contract accepts it. Whether the
three fit together is checked here: a registry is portable and a policy belongs
to a tenant, while the bindings say what exists on this one machine.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from ..basics import installed_directory as installed_directory
from ..contracts import Contract, LocalBindings, ModelRegistry, TrustedPolicy
from ..contracts.project import EndpointBinding
from ..contracts.registry import ExclusionReason, ModelEntry
from .documents import (
    ConfigError,
    Problem,
    close,
    content_digest,
    decode,
    open_directory,
    ownership_problem,
    parse,
    read_at,
)

REGISTRY_FILE = "registry.yaml"
TRUSTED_POLICY_FILE = "trusted-policy.yaml"
BINDINGS_FILE = "bindings.local.yaml"


@dataclass(frozen=True)
class Adapter:
    """What the router knows about a runtime adapter before the adapter exists (TCD-64)."""

    #: The ways it can authenticate.
    auth: frozenset[str]
    #: Whose subscription the vendor's client signs in to. ``None``: it has no login of its own.
    subscription_issuer: str | None = None


#: Runtime adapters. A model fits the router when it names one of these and one of
#: its auth modes: adding such a model is a change of the registry and of nothing
#: else. The issuer is not the registry's to say: a login of the Claude client is
#: Anthropic's whatever an entry calls its manufacturer.
ADAPTERS: Mapping[str, Adapter] = MappingProxyType(
    {
        "claude-code": Adapter(frozenset({"native_subscription", "api_key"}), "anthropic"),
        "codex": Adapter(frozenset({"native_subscription", "api_key"}), "openai"),
        "openai-compatible": Adapter(frozenset({"api_key"})),
    }
)


@dataclass(frozen=True)
class Snapshot:
    """One consistent reading of the router configuration directory."""

    registry: ModelRegistry
    trusted: TrustedPolicy
    bindings: LocalBindings
    #: Content digest of the registry and of the trusted policy, by file name.
    digests: Mapping[str, str]

    def unusable(self) -> Mapping[str, ExclusionReason]:
        """Enabled models this machine cannot run for this tenant, and the first reason.

        Not a defect of the configuration: a shared registry lists more than one
        installation uses. It is what an operator wants to see after an edit.
        """
        reasons: dict[str, ExclusionReason] = {}
        for entry in self.registry.models:
            reason = _unusable(entry, self.trusted, self.bindings)
            if entry.enabled and reason is not None:
                reasons[entry.id] = reason
        return reasons


def _unusable(
    entry: ModelEntry, trusted: TrustedPolicy, bindings: LocalBindings
) -> ExclusionReason | None:
    if entry.tenant != trusted.tenant:
        return "tenant"
    if entry.manufacturer not in trusted.allowed_manufacturers:
        return "manufacturer"
    if entry.provider not in trusted.allowed_providers:
        return "provider"
    bound = any(
        (account.name, account.runtime_adapter, account.tenant, account.credential)
        == (entry.account, entry.runtime_adapter, entry.tenant, entry.auth.credential)
        for account in bindings.accounts
    )
    if entry.auth.mode == "native_subscription" and not bound:
        return "account"
    return None


def cross_problems(
    registry: ModelRegistry, trusted: TrustedPolicy, bindings: LocalBindings
) -> list[Problem]:
    """Where three valid documents do not describe one installation."""
    problems: list[Problem] = []

    for index, entry in enumerate(registry.models):
        if not entry.enabled:
            continue  # an entry may be prepared for an adapter that does not exist yet
        adapter = ADAPTERS.get(entry.runtime_adapter)
        where = f"models/{index}"
        if adapter is None:
            problems.append(
                Problem(
                    REGISTRY_FILE,
                    f"{where}/runtime_adapter",
                    f"model '{entry.id}' is enabled for a runtime adapter the router does not have",
                )
            )
        elif entry.auth.mode not in adapter.auth:
            problems.append(
                Problem(
                    REGISTRY_FILE,
                    f"{where}/auth/mode",
                    f"model '{entry.id}': adapter '{entry.runtime_adapter}' does not support "
                    f"'{entry.auth.mode}'",
                )
            )
        elif (
            entry.auth.mode == "native_subscription"
            and entry.manufacturer != adapter.subscription_issuer
        ):
            # The manufacturer decides eligibility and who may review whom. For a
            # native login it follows from the client, not from what an entry says.
            problems.append(
                Problem(
                    REGISTRY_FILE,
                    f"{where}/manufacturer",
                    f"model '{entry.id}': the login of '{entry.runtime_adapter}' is "
                    f"{adapter.subscription_issuer}'s, and the entry names another manufacturer",
                )
            )

    for index, identity in enumerate(bindings.identities):
        if identity.tenant != trusted.tenant:
            problems.append(
                Problem(
                    BINDINGS_FILE,
                    f"identities/{index}/tenant",
                    f"principal '{identity.principal}' is of a tenant this installation has "
                    "no trusted policy for",
                )
            )
    for index, account in enumerate(bindings.accounts):
        if account.tenant != trusted.tenant:
            problems.append(
                Problem(
                    BINDINGS_FILE,
                    f"accounts/{index}/tenant",
                    f"account '{account.name}' is bound for another tenant than the policy's",
                )
            )

    for index, runtime in enumerate(bindings.runtimes):
        if runtime.runtime_adapter not in ADAPTERS:
            problems.append(
                Problem(
                    BINDINGS_FILE,
                    f"runtimes/{index}/runtime_adapter",
                    f"a client is bound for '{runtime.runtime_adapter}', a runtime adapter the "
                    "router does not have",
                )
            )

    # A native login is one person's. Two principals behind one machine's logins
    # would be two people on one subscription, whoever started the run.
    people = {identity.principal for identity in bindings.identities}
    natives = [a.name for a in bindings.accounts if a.credential.startswith("native:")]
    if natives and len(people) > 1:
        problems.append(
            Problem(
                BINDINGS_FILE,
                "accounts",
                "a native login belongs to one person, and these bindings serve "
                f"{len(people)} principals",
            )
        )

    granted = {
        grant.project: set(grant.principals) & people
        for grant in trusted.grants
        if grant.principals
    }
    for index, binding in enumerate(bindings.projects):
        if not granted.get(binding.project):
            problems.append(
                Problem(
                    BINDINGS_FILE,
                    f"projects/{index}/project",
                    f"project '{binding.project}' is bound here and granted to nobody on this "
                    "machine",
                )
            )
        if binding.project == trusted.default_project:
            # The default has no documents: a binding would give its name documents of a
            # repository or of the operator's, and one version two contents (ADR 0024).
            problems.append(
                Problem(
                    BINDINGS_FILE,
                    f"projects/{index}/project",
                    f"project '{binding.project}' is the trusted policy's default_project, "
                    "which is bound to no workspace",
                )
            )
    problems += _reader_problems(trusted, bindings)
    return problems


def _never_read(bound: EndpointBinding, bindings: LocalBindings) -> str | None:
    """Why an endpoint's credential is never read for the router's own calls, whatever the
    machine holds (``credentials.resolve``), or ``None``. Nothing is looked up."""
    # Here and not above: the resolver reads this module.
    from .credentials import CredentialError, vault_parts

    if bound.credential is None:
        return None
    scheme, _, rest = bound.credential.partition(":")
    if scheme == "vault" and bindings.vault is not None:
        try:
            vault_parts(rest)
        except CredentialError as error:
            return f"is not used: its credential is not one a vault program is asked for: {error}"
        return None
    if scheme in ("env", "file"):
        return None
    if scheme == "native":
        return "is not used: its credential is a native login, which the router never reads"
    if scheme == "vault":
        return "is not used: its credential is a vault: reference, and no vault program is bound"
    return f"is not used: its credential is a {scheme}: reference, which the router cannot read"


def _reader_problems(trusted: TrustedPolicy, bindings: LocalBindings) -> list[Problem]:
    """Context readers that could not read: not held to the grant by the trusted policy's
    rules, or on an endpoint the router's own profile cannot read them through (ADR 0028).
    Found when the configuration is loaded, not at the first run that names an issue."""
    if bindings.context is None:
        return []
    # Here and not above: the readers are the intake's and the broker's, which read this module.
    from ..intake.context import Readers
    from ..tools.rules import classification, split
    from ..tools.surface import misbound

    def unusable_for(tool: str, bound: EndpointBinding) -> str | None:
        """Why a reader cannot be called on a router's endpoint, as the broker would find."""
        wrong = misbound(bound)
        if wrong is not None:
            return f"is not used: {wrong}"
        parts = split(tool)
        if bound.server is not None and (parts is None or parts[0] != bound.server):
            # A direct endpoint is one server, and serves that server's tools alone.
            return f"is server '{bound.server}' alone, and serves no tool of another"
        return _never_read(bound, bindings)

    routers = [one for one in bindings.endpoints if "router" in one.profiles]
    problems: list[Problem] = []
    for index, reader in enumerate(bindings.context.jira):
        bound = next((one for one in routers if one.name == reader.endpoint), None)
        said = f"context reader '{reader.tool}': endpoint '{reader.endpoint}'"
        why = "is not bound for the router" if bound is None else unusable_for(reader.tool, bound)
        if why is not None:
            problems.append(
                Problem(BINDINGS_FILE, f"context/jira/{index}/endpoint", f"{said} {why}")
            )
    viking = bindings.context.openviking
    # With no search, or no document to read, OpenViking is not asked (``Readers.check``).
    searched = viking is not None and viking.resources > 0 and viking.searches > 0
    for tool in (viking.search, viking.read) if viking is not None and searched else ():
        if not any(unusable_for(tool, one) is None for one in routers):
            problems.append(
                Problem(
                    BINDINGS_FILE,
                    "context/openviking",
                    f"context reader '{tool}': no endpoint bound for the router can serve it",
                )
            )
    unusable = Readers.of(bindings.context).check(classification(trusted))
    if unusable is not None:
        problems.append(
            Problem(BINDINGS_FILE, "context", f"context readers: {unusable} in the trusted policy")
        )
    return problems


def load(directory: Path) -> Snapshot:
    """Read, validate and cross-check the configuration directory.

    Raises ``ConfigError`` with every problem of every document. Nothing of a
    refused configuration is used, not even the documents that were fine.

    The directory is opened once and checked as opened; the three files are read
    inside it, so what is validated is what was read and one reading is of one
    directory.
    """
    names = (REGISTRY_FILE, TRUSTED_POLICY_FILE, BINDINGS_FILE)
    unreadable = ConfigError([Problem(name, "(file)", "missing or unreadable") for name in names])
    try:
        handle = open_directory(directory)
    except OSError:
        raise unreadable from None
    try:
        try:
            status = os.fstat(handle)
        except OSError:
            raise unreadable from None
        return _load(handle, status, names)
    finally:
        close(handle)


def _load(directory: int, status: os.stat_result, names: tuple[str, ...]) -> Snapshot:
    reason = ownership_problem(status)
    if reason is not None:
        raise ConfigError([Problem(name, "(directory)", reason) for name in names])
    problems: list[Problem] = []

    def read[C: Contract](name: str, contract: type[C]) -> C | None:
        try:
            return parse(contract, decode(read_at(directory, name, name), name), name)
        except ConfigError as error:
            problems.extend(error.problems)
            return None

    registry = read(REGISTRY_FILE, ModelRegistry)
    trusted = read(TRUSTED_POLICY_FILE, TrustedPolicy)
    bindings = read(BINDINGS_FILE, LocalBindings)
    if registry is None or trusted is None or bindings is None:
        raise ConfigError(problems)
    problems = cross_problems(registry, trusted, bindings)
    if problems:
        raise ConfigError(problems)
    return Snapshot(
        registry=registry,
        trusted=trusted,
        bindings=bindings,
        digests=MappingProxyType(
            {
                REGISTRY_FILE: content_digest(registry),
                TRUSTED_POLICY_FILE: content_digest(trusted),
            }
        ),
    )
