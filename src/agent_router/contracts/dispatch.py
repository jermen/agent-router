"""Whether one dispatch may happen: one rule, asked before it and asked again at the gate.

The router asks before every dispatch (``RunConfiguration.dispatch_refusal``)
and the gate asks once more about every dispatch a run recorded
(``gate.recorded_dispatch_blockers``). Both ask here, so the two cannot come to
differ in what they look at.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .base import RiskLevel, Role, Sensitivity, UseMode, sensitivity_rank
from .project import EffectivePolicy
from .registry import ExclusionReason, ModelEntry, ModelRegistry
from .run import PROFILE_FOR_ROLE

#: Why a dispatch may not happen: the model may not have the data, is not
#: qualified for the work, is not a registered fallback, or would start billing
#: without the person's word.
DispatchRefusal = Literal[
    "sensitivity",
    "tenant",
    "manufacturer",
    "provider",
    "use_mode",
    "account",
    "disabled",
    "model",
    "qualification",
    "fallback",
    "paid_fallback_consent",
]


@dataclass(frozen=True)
class DispatchTerms:
    """What a dispatch is judged by.

    ``policy`` and ``registry`` are the least of it: a policy and the registry
    the run pinned. With the accepted policy and nothing else they are the
    run's pins, and say what the run could ever do. With the policy in force,
    the operator's registry of the moment and the logins the machine cannot
    use they say what it may do now. The present only takes: a model, a
    qualification or a fallback step counts when the pins and the present both
    have it.
    """

    #: The accepted policy, or what a later trusted policy has left of it.
    policy: EffectivePolicy
    #: The registry the run pinned.
    registry: ModelRegistry
    #: The operator's registry of the moment, when the question is about now.
    in_force: ModelRegistry | None = None
    #: Models whose native login the machine cannot use at the moment.
    unbound: frozenset[str] = frozenset()
    #: By child profile, the canonical names of the tools a dispatch of it is given, as the
    #: configuration says (``config.resolve``): what it is handed of them counts in its size
    #: (ADR 0029). A profile that is not listed is given none.
    tools: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def given(self, role: Role) -> tuple[str, ...]:
        """The tools a dispatch of the role is given, by their canonical names."""
        profile = PROFILE_FOR_ROLE[role]
        return next((names for name, names in self.tools if name == profile), ())

    def _registries(self) -> tuple[ModelRegistry, ...]:
        pinned = (self.registry,)
        return pinned if self.in_force is None else (*pinned, self.in_force)

    def _withdrawn(
        self, pinned: ModelEntry, sensitivity: Sensitivity, use_mode: UseMode
    ) -> ExclusionReason | None:
        """What the operator's registry of the moment takes from a pinned model.

        A model that was disabled or removed, or whose ID now names something
        else, a mode whose terms were withdrawn, a lower sensitivity ceiling.
        What the trusted policy took is in ``policy`` already.
        """
        assert self.in_force is not None
        entry = self.in_force.get(pinned.id)
        if entry is None or not entry.enabled or not pinned.same_model(entry):
            return "disabled"
        if not entry.allows(use_mode):
            return "use_mode"
        if sensitivity_rank(sensitivity) > sensitivity_rank(entry.max_sensitivity):
            return "sensitivity"
        return None

    def exclusion(
        self, model: str, sensitivity: Sensitivity, use_mode: UseMode
    ) -> ExclusionReason | None:
        """Why one model may not receive data of this sensitivity in this use mode.

        A model the pinned registry does not know is ``disabled``: there is
        nothing to enable. Data above the policy's own ceiling is for no model
        at all.
        """
        entry = self.registry.get(model)
        if entry is None:
            return "disabled"
        reason = entry.excluded(
            self.policy,
            bound=model not in self.unbound,
            sensitivity=sensitivity,
            use_mode=use_mode,
        )
        if reason is None and sensitivity_rank(sensitivity) > sensitivity_rank(
            self.policy.max_sensitivity
        ):
            return "sensitivity"
        if reason is None and self.in_force is not None:
            return self._withdrawn(entry, sensitivity, use_mode)
        return reason

    def qualified(
        self, model: str, role: Role, risk: RiskLevel | None = None, task_class: str | None = None
    ) -> bool:
        """Whether the model is qualified for the work, by every registry asked.

        A qualification the operator has withdrawn or lowered since does not
        carry a running run any further.
        """
        return all(
            (entry := registry.get(model)) is not None and entry.qualified(role, risk, task_class)
            for registry in self._registries()
        )

    def may_replace(self, replaces: str, model: str) -> bool:
        """Whether ``model`` is a fallback of ``replaces``: an edge of every registry asked.

        The edge is the operator's word about one model. An entry that was
        removed has none, and neither has an ID that names another model, login
        or route now than the run pinned: what the operator allows the new
        bearer of the name says nothing about the model that failed.
        """
        entries = [registry.get(replaces) for registry in self._registries()]
        first = entries[0]
        return first is not None and all(
            entry is not None and model in entry.fallback and first.same_model(entry)
            for entry in entries
        )

    def paid_fallback(self, replaces: str, model: str) -> bool:
        """Whether the step needs the person's stated budget, by any of the prices asked."""
        return any(registry.paid_fallback(replaces, model) for registry in self._registries())

    def refusal(
        self,
        model: str,
        role: Role,
        *,
        sensitivity: Sensitivity,
        use_mode: UseMode,
        risk: RiskLevel | None = None,
        task_class: str | None = None,
        replaces: str | None = None,
        consent: bool = False,
    ) -> DispatchRefusal | None:
        """Why this dispatch may not happen, or ``None``.

        May the model have the data, is it qualified for the role at this risk,
        and, when it takes over from another model, is that a registered step
        the person has agreed to pay for. ``consent`` is the budget the request
        stated.
        """
        reason = self.exclusion(model, sensitivity, use_mode)
        if reason is not None:
            return reason
        if not self.qualified(model, role, risk, task_class):
            return "qualification"
        if replaces is not None and replaces != model:
            if not self.may_replace(replaces, model):
                return "fallback"
            if self.paid_fallback(replaces, model) and not consent:
                return "paid_fallback_consent"
        return None
