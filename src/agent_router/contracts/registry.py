"""Provider-neutral model registry.

Adding a model that fits an existing runtime adapter is a configuration change.
The registry states facts and their provenance; unknown cost and quota stay
explicitly unknown, and a use mode nobody verified stays disabled.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from .base import (
    Contract,
    CredentialRef,
    RiskLevel,
    Role,
    Sensitivity,
    ShortText,
    Slug,
    Usd,
    UseMode,
    Version,
    VersionedContract,
    risk_rank,
    sensitivity_rank,
    unique,
)
from .project import EffectivePolicy, LocalBindings

ExclusionReason = Literal[
    "sensitivity", "tenant", "manufacturer", "provider", "use_mode", "account", "disabled", "model"
]
SourceUrl = Annotated[str, StringConstraints(pattern=r"^https://[^\s@]+$", max_length=500)]


class AuthBinding(Contract):
    """How the runtime authenticates.

    ``native_subscription`` means the vendor's own CLI with its own login. Its
    token is never read, exported or replayed by the router, so the only
    credential reference it accepts is ``native:<account>``.
    """

    mode: Literal["native_subscription", "api_key"]
    credential: CredentialRef

    @model_validator(mode="after")
    def _no_token_relay(self) -> Self:
        native = self.credential.startswith("native:")
        if (self.mode == "native_subscription") != native:
            raise ValueError(
                "a subscription login stays inside its native runtime (native:<account>); "
                "an API key is referenced from a secret store"
            )
        return self


class UseModeTerms(Contract):
    """Provider terms for one use mode, with a dated source."""

    mode: UseMode
    status: Literal["verified", "unverified", "prohibited"]
    verified_on: date | None = None
    source: SourceUrl | None = None

    @model_validator(mode="after")
    def _verified_has_source(self) -> Self:
        if self.status == "verified" and not (self.verified_on and self.source):
            raise ValueError("a verified use mode records when and where it was verified")
        return self


class CostModel(Contract):
    """Marginal price per million tokens, when there is one."""

    kind: Literal["metered", "subscription", "unknown"]
    input_usd_per_mtok: Usd | None = None
    cached_input_usd_per_mtok: Usd | None = None
    output_usd_per_mtok: Usd | None = None

    @model_validator(mode="after")
    def _prices(self) -> Self:
        priced = self.input_usd_per_mtok is not None and self.output_usd_per_mtok is not None
        any_price = any(
            price is not None
            for price in (
                self.input_usd_per_mtok,
                self.cached_input_usd_per_mtok,
                self.output_usd_per_mtok,
            )
        )
        if self.kind == "metered" and not priced:
            raise ValueError("a metered model states its input and output prices")
        if self.kind != "metered" and any_price:
            raise ValueError(f"a '{self.kind}' cost model must not invent a price")
        return self


class Quota(Contract):
    """What is known in advance about capacity. ``unknown`` is not unlimited.

    ``fixed`` states a request limit per window. ``reported`` means the runtime
    tells its remaining capacity while running; those observations are telemetry
    and have no place in the registry.
    """

    kind: Literal["unknown", "reported", "fixed"]
    limit: int | None = Field(ge=1, default=None)
    window_s: int | None = Field(ge=60, default=None)

    @model_validator(mode="after")
    def _fixed_has_limit(self) -> Self:
        stated = (self.limit is not None, self.window_s is not None)
        if stated != ((self.kind == "fixed"),) * 2:
            raise ValueError("only a fixed quota states a limit and a window, and it states both")
        return self


class Qualification(Contract):
    """Measured fitness for a role, up to a risk level, with its evidence.

    ``max_risk`` is how strong the model is in that role: a reviewer of a run
    must be qualified as a reviewer up to the run's risk, so the weakest
    acceptable reviewer of a risk level is defined here, per model, by the
    operator. ``task_classes`` limits the qualification to kinds of work; without
    any it covers every kind. A limited qualification counts only for work whose
    class is known to be one of them. ``tier`` orders models of one role for
    routing and decides nothing by itself.
    """

    role: Role
    max_risk: RiskLevel
    tier: int = Field(ge=1, le=5)
    task_classes: tuple[Slug, ...] = ()
    evidence: ShortText | None = None
    qualified_on: date | None = None


class ModelEntry(Contract):
    """One usable (model, runtime, account) combination.

    ``manufacturer`` is who made the model. ``provider`` is who serves it; a
    reseller or gateway is never the manufacturer.
    """

    id: Slug
    family: Slug
    manufacturer: Slug
    provider: Slug
    model: ShortText
    runtime_adapter: Slug
    auth: AuthBinding
    account: Slug
    tenant: Slug
    use_modes: tuple[UseModeTerms, ...] = Field(min_length=1)
    capabilities: tuple[Slug, ...] = ()
    context_window: int = Field(ge=1000)
    max_output_tokens: int | None = Field(ge=1, default=None)
    max_sensitivity: Sensitivity
    qualifications: tuple[Qualification, ...] = ()
    cost: CostModel
    quota: Quota
    concurrency: int = Field(ge=1, le=64)
    fallback: tuple[Slug, ...] = ()
    enabled: bool

    @model_validator(mode="after")
    def _sound(self) -> Self:
        if not unique(tuple(terms.mode for terms in self.use_modes)):
            raise ValueError(f"model '{self.id}' lists a use mode twice")
        if self.enabled and not any(terms.status == "verified" for terms in self.use_modes):
            raise ValueError(f"model '{self.id}' is enabled without a verified use mode")
        if self.auth.mode == "native_subscription" and any(
            terms.mode is UseMode.UNATTENDED and terms.status == "verified"
            for terms in self.use_modes
        ):
            raise ValueError(
                f"model '{self.id}': a personal subscription login is never used unattended"
            )
        if self.auth.mode == "native_subscription" and self.provider != self.manufacturer:
            # A login of the vendor's own client, pointed at somebody else's
            # endpoint, is a relayed subscription whatever the credential is called.
            raise ValueError(
                f"model '{self.id}': a subscription login is served by the model's "
                "manufacturer, never by a reseller or a gateway"
            )
        if self.cost.kind == "subscription" and self.auth.mode != "native_subscription":
            raise ValueError(f"model '{self.id}': only a native login has subscription cost")
        if self.cost.kind == "metered" and self.auth.mode != "api_key":
            raise ValueError(f"model '{self.id}': metered cost belongs to API-key auth")
        if not unique(self.fallback) or self.id in self.fallback:
            raise ValueError(f"model '{self.id}' has a duplicate or self fallback")
        return self

    def allows(self, mode: UseMode) -> bool:
        """Only an enabled model with this use mode verified may run in it."""
        return self.enabled and any(
            terms.mode is mode and terms.status == "verified" for terms in self.use_modes
        )

    def qualified(
        self, role: Role, risk: RiskLevel | None = None, task_class: str | None = None
    ) -> bool:
        """Qualified for the role, up to ``risk`` when one is given, for this kind of work.

        A qualification that names task classes covers those and no other, so it
        does not count while the kind of work is unknown. One that names none
        covers every kind.
        """
        return any(
            q.role is role
            and (risk is None or risk_rank(q.max_risk) >= risk_rank(risk))
            and (not q.task_classes or task_class in q.task_classes)
            for q in self.qualifications
        )

    def bound_on(self, bindings: LocalBindings) -> bool:
        """Whether a machine can use this model's login as the registry describes it.

        A registry is portable; logins are not. A subscription model is usable
        only where its account is bound for the same runtime and tenant and
        under the same credential reference, so one person's installation never
        runs on another's login and an adapter is never left with two answers
        about which login to use. Any other model needs no login of its own.
        """
        return self.auth.mode != "native_subscription" or any(
            (account.name, account.runtime_adapter, account.tenant, account.credential)
            == (self.account, self.runtime_adapter, self.tenant, self.auth.credential)
            for account in bindings.accounts
        )

    def excluded(
        self,
        policy: EffectivePolicy,
        *,
        bound: bool,
        sensitivity: Sensitivity,
        use_mode: UseMode,
    ) -> ExclusionReason | None:
        """Why this model may not receive a run's data, or ``None`` when it may.

        ``bound`` is whether the machine can use the model's login
        (``bound_on``). The question is put this way for whoever asks about a
        moment whose bindings are not at hand any more and has the fact on
        record instead (``GateDecision.unbound``).
        """
        if not self.enabled:
            return "disabled"
        if self.tenant != policy.tenant:
            return "tenant"
        if self.manufacturer not in policy.allowed_manufacturers:
            return "manufacturer"
        if self.provider not in policy.allowed_providers:
            return "provider"
        if policy.allowed_models is not None and self.id not in policy.allowed_models:
            return "model"
        if not self.allows(use_mode):
            return "use_mode"
        if not bound:
            # Unbound here, or the two documents disagree about which login it is.
            return "account"
        if sensitivity_rank(sensitivity) > sensitivity_rank(self.max_sensitivity):
            return "sensitivity"
        return None

    def exclusion(
        self,
        policy: EffectivePolicy,
        bindings: LocalBindings,
        *,
        sensitivity: Sensitivity,
        use_mode: UseMode,
    ) -> ExclusionReason | None:
        """``excluded`` on a machine: the eligibility decision of a run over the registry.

        It is taken before any classifier sees task content and again for every
        fallback and escalation.
        """
        return self.excluded(
            policy, bound=self.bound_on(bindings), sensitivity=sensitivity, use_mode=use_mode
        )

    def same_model(self, other: ModelEntry) -> bool:
        """Whether another entry of this ID still is the same model, login and route.

        An ID is a name the operator gives. What was said about one bearer of
        it says nothing about the next.
        """
        return (
            self.manufacturer,
            self.provider,
            self.model,
            self.runtime_adapter,
            self.auth,
            self.account,
            self.tenant,
        ) == (
            other.manufacturer,
            other.provider,
            other.model,
            other.runtime_adapter,
            other.auth,
            other.account,
            other.tenant,
        )


class ModelRegistry(VersionedContract):
    version: Version
    models: tuple[ModelEntry, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _references(self) -> Self:
        ids = tuple(entry.id for entry in self.models)
        if not unique(ids):
            raise ValueError("model ids must be unique")
        tenants = {entry.id: entry.tenant for entry in self.models}
        for entry in self.models:
            missing = set(entry.fallback) - set(ids)
            if missing:
                raise ValueError(f"model '{entry.id}' falls back to unknown {sorted(missing)}")
            foreign = sorted(t for t in entry.fallback if tenants[t] != entry.tenant)
            if foreign:
                raise ValueError(
                    f"model '{entry.id}' falls back to {foreign} of another tenant: "
                    "a fallback never moves a run's data to another tenant's account"
                )
        return self

    def get(self, model_id: str) -> ModelEntry | None:
        return next((entry for entry in self.models if entry.id == model_id), None)

    def paid_fallback(self, source: str, target: str) -> bool:
        """A fallback that may start charging where the first choice did not.

        Such a step is never taken silently: it needs the caller's stated budget
        (``TaskRequest.budget``) or the run blocks with ``paid_fallback_consent``.
        Only a subscription is known not to bill per use. A model whose price
        is unknown may bill, so a step to it needs the same consent as a step to
        a metered one; a run already on a metered model has given it.
        """
        first, second = self.get(source), self.get(target)
        return (
            first is not None
            and second is not None
            and second.cost.kind != "subscription"
            and first.cost.kind != "metered"
        )
