"""A model's claim about a task: asked of an inexpensive model that may see it and is qualified.

Which models may be asked follows from the context's eligibility, decided by
policy before any model saw the task (``TaskContext.eligibility``), and from
the registry's qualifications for the role ``classifier``. Among those the
cheapest known is asked first. A model is asked again whether it may have the
data right before it is asked (``RunConfiguration.exclusion``): what was
eligible when the context was put together may have been withdrawn since.

A model is shown what the evaluation asks a classifier with (the same
instructions, schema and form of a task, ``evaluation.prompts``): an answer to
another question would be measured by a qualification it does not have. The
answer is read as a ``ModelRiskClaim``, or it is no answer. Which model gave
it is the router's word, not the answer's: the claim names the model that was
asked, whatever the answer calls it (a model may call itself by its provider's
name). No answer, from every model asked, is a missing claim, which the
assessment takes as high risk.

The first model asked is the cheapest that may be. A second is asked only as
a fallback of the first, after it gave no claim: along an edge the registry
names, by the dispatch rule (``RunConfiguration.dispatch_refusal``) asked of
the run as it is then (``refresh``, asked again before the second: the first
may have taken a while), and, where the step may bill, with the budget the
request stated as consent. Its question is made under the run as it is then
too. ``Ask`` is told which model it takes over from, so whoever dispatches
holds it to the same rule (TCD-69).

What a model is shown is the context as it is still granted (``withheld``
items are not), what the request names that is not in it, and a plan or a
diff only as an item admitted for this run (``context.admit``). The question
as it is handed to a model (``EvalRequest.canonical_json``, the evaluation's
own form) is at most the context's budget, ``ROUTER_TEXT`` and
``FIXED_TEXT`` in bytes: its framing and escaping are counted, not only its
text. One that is larger is asked of nobody.

A classifier's word on a plan or a diff (``judge``) is bound to the run and to
the digest of the subject's bytes (``Judged``): the assessment it is used in
holds it to both.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from ..config.resolve import RunConfiguration
from ..contracts.base import Role, UseMode, sensitivity_rank
from ..contracts.evaluation import EvalContext, EvalInput, EvalRequest
from ..contracts.identity import RunIdentity
from ..contracts.redaction import tokens
from ..contracts.risk import ModelRiskClaim
from ..contracts.task import ContextItem, TaskContext, TaskRequest
from ..evaluation import prompts
from ..evaluation.subject import read_answer
from ..routing.route import Tokens, limits, sized
from .context import bound, named_issues, subject_of, withheld

#: Asks one model one question and gives back what the model answered, or ``None``.
#: The third argument names the model whose attempt this one takes over from, if any.
Ask = Callable[[str, EvalRequest, str | None], object]


class Unfit:
    """What an ``Ask`` gives for a model it did not ask: the question as handed is more than
    the model can be held to read under the terms as they are now. Nothing was held for it.
    It is no try, and nothing falls back from it: the next model is chosen as if it had not
    been a candidate, on the run as it is then."""

    def __repr__(self) -> str:
        return "UNFIT"


UNFIT = Unfit()
#: The run as it is at this moment (``Configuration.refresh``), or ``None``: it cannot go on.
Refresh = Callable[[], RunConfiguration | None]

#: The router's own text in what a classifier is shown beyond the context: the title
#: (500 characters of a requirement's first line), a sentence that points to a long
#: request, and the list of what the request names that is not in the context.
ROUTER_TEXT = 8_192
#: The instructions and the schema of the question, as fixed text of the router.
FIXED_TEXT = 32_768

#: How many models are asked before the claim is said to be missing.
TRIES = 2
#: The most text one piece of context is shown as (the contract's long text).
PIECE = 20_000
Kind = Literal["ticket", "tool_output", "monitoring", "document", "test_output"]
_KINDS: dict[str, Kind] = {"jira": "ticket", "openviking": "document", "monitoring": "monitoring"}


def _price(run: RunConfiguration, model: str) -> Decimal | None:
    """What a model costs at the margin, per million tokens in and out; ``None``: not known."""
    entry = run.snapshot.registry.get(model)
    if entry is None:
        return None
    cost = entry.cost
    if cost.kind == "subscription":
        return Decimal(0)
    if cost.kind == "metered" and cost.input_usd_per_mtok is not None:
        return cost.input_usd_per_mtok + (cost.output_usd_per_mtok or Decimal(0))
    return None


def candidates(run: RunConfiguration, context: TaskContext) -> tuple[str, ...]:
    """The models that may be asked, the cheapest known first, in the registry's order otherwise.

    Eligible for the context's data, and qualified as a classifier at some
    level: how risky the task is, is what is asked.
    """
    order = {entry.id: place for place, entry in enumerate(run.snapshot.registry.models)}
    found = [
        model
        for model in context.eligibility.eligible_models
        if run.qualified(model, Role.CLASSIFIER)
    ]

    def cheapest(model: str) -> tuple[int, Decimal, int]:
        price = _price(run, model)
        return (price is None, price or Decimal(0), order.get(model, len(order)))

    return tuple(sorted(found, key=cheapest))


def _pieces(item_id: str, text: str) -> list[tuple[str, str]]:
    if len(text) <= PIECE:
        return [(item_id, text)]
    return [
        (f"{item_id[:48]}-part-{number}", text[start : start + PIECE])
        for number, start in enumerate(range(0, len(text), PIECE), 1)
    ]


def _context(item: ContextItem) -> list[EvalContext]:
    kind: Kind = _KINDS.get(item.source.kind, "tool_output")
    return [
        EvalContext(id=piece_id, kind=kind, text=piece)
        for piece_id, piece in _pieces(item.id, item.text)
        if piece
    ]


def _missing(context: TaskContext, request: TaskRequest, gone: set[str]) -> str:
    """What the request names that is not in the context, in the router's words."""
    kept = {item.source.uri for item in context.items if item.id not in gone}
    why = {one.source.uri: one.reason for one in context.omitted}
    lines = [
        f"- jira:{key} ({why.get(f'jira:{key}', 'withdrawn')})"
        for key in named_issues(request)
        if f"jira:{key}" not in kept
    ]
    if request.task.text is not None and "request:text" not in kept:
        lines.append("- the request's own words")
    if not lines:
        return ""
    return "\n".join(["The request names these, and they are not in the context:", *lines])[:2000]


def shown(
    run: RunConfiguration,
    context: TaskContext,
    request: TaskRequest,
    you: str,
    *,
    subject: ContextItem | None = None,
) -> EvalRequest:
    """What a classifier is shown of a run: the person's words as the request, the rest as data.

    Only items whose source the policy in force still grants; what the request
    names and the context lacks is said. ``subject`` is a plan or a diff to
    assess again, admitted as an item of the context (``context.admit``).
    """
    gone = {item.id for item in withheld(run, context)}
    if subject is not None:
        if subject_of(context, subject) is None:
            raise ValueError("a subject is shown as an item admitted for this context's run")
        if (
            sensitivity_rank(subject.sensitivity)
            > sensitivity_rank(context.eligibility.max_sensitivity)
            or context.tokens_used + subject.tokens > context.token_budget
        ):
            raise ValueError("a subject is shown within the context's label and budget")
    asked = next(
        (item.text for item in context.items if item.source.kind == "user" and item.id not in gone),
        None,
    )
    key = request.task.jira_key
    words = asked or f"Do what Jira issue {key} in the context asks."
    items = [item for item in context.items if item.source.kind != "user" and item.id not in gone]
    pieces = [piece for item in items for piece in _context(item)]
    if len(words) > PIECE:
        # Shown whole, as data, rather than cut: what the end of it asks may be the risk.
        whole = _pieces("request", words)
        pieces = [EvalContext(id=one, kind="document", text=text) for one, text in whole] + pieces
        words = (
            f"Do what the person asked. It is too long for this field and is in the context "
            f"as {whole[0][0]} to {whole[-1][0]}, in that order."
        )
    if subject is not None:
        pieces += [
            EvalContext(id=piece_id, kind="tool_output", text=piece)
            for piece_id, piece in _pieces(subject.id, subject.text)
            if piece
        ]
    missing = _missing(context, request, gone)
    if missing:
        pieces.append(EvalContext(id="not-in-context", kind="tool_output", text=missing))
    first = next((item.text for item in items if item.purpose == "requirement"), words)
    title = (first.strip().splitlines() or [words])[0][:500] or words[:500]
    return EvalRequest(
        contract_version="1",
        you=you,
        instructions=prompts.INSTRUCTIONS["classifier"],
        answer_schema=prompts.schema("classifier"),
        input=EvalInput(
            contract_version="1",
            role="classifier",
            title=title,
            request=words,
            context=tuple(pieces),
            files=(),
            answer="ModelRiskClaim",
        ),
    )


def disclosed(question: EvalRequest) -> int:
    """How many tokens of text a question shows a model, by the bound of ``redact.tokens``."""
    given = question.input
    return (
        tokens(given.title)
        + tokens(given.request)
        + sum(tokens(piece.text) for piece in given.context)
    )


def handed(question: EvalRequest) -> int:
    """How many bytes a question is as a model is handed it: its whole canonical JSON."""
    return len(question.canonical_json().encode("utf-8"))


def fits(question: EvalRequest, context: TaskContext) -> bool:
    """Whether a question is no more than the context's budget and the router's own text.

    Both as its text (``disclosed``) and as the document it is handed as
    (``handed``), with its framing and escaping: text that escapes to twice
    its length is twice the size it was counted at.
    """
    return (
        disclosed(question) <= context.token_budget + ROUTER_TEXT
        and handed(question) <= context.token_budget + ROUTER_TEXT + FIXED_TEXT
    )


def read(answer: object, you: str) -> ModelRiskClaim | None:
    """A model's answer as a claim of that model, or ``None``.

    The answer is one JSON document as text and nothing else, as the model was
    told. It is the answer of ``you``, the model that was asked: the name it
    gives itself is not what makes it so, and is replaced by ``you``.
    """
    if not isinstance(answer, str):
        return None
    try:
        document = json.loads(answer)
    except (ValueError, RecursionError):
        return None
    if not isinstance(document, dict):
        return None
    found = read_answer("classifier", {**document, "model": you}, you)
    return None if found is None else found.claim


@dataclass(frozen=True)
class Judged:
    """A classifier's word on one subject of one run: its claim, or that none was given.

    Made by ``judge`` only. ``subject`` is the item the subject was admitted
    as, which names the run and the digest of the subject's bytes
    (``context.subject_uri``); ``assess.reassess`` holds it to both.
    """

    run_id: str
    subject: ContextItem
    claim: ModelRiskClaim | None


def classify(
    run: RunConfiguration,
    identity: RunIdentity,
    context: TaskContext,
    request: TaskRequest,
    ask: Ask,
    *,
    use_mode: UseMode,
    refresh: Refresh | None = None,
    tries: int = TRIES,
    tokens: Tokens | None = None,
) -> ModelRiskClaim | None:
    """A claim about the request of the first model that gave one; ``None``: none did.

    At most ``tries`` models are asked. ``run`` is the run as it was refreshed
    for this question; ``refresh`` gives it as it is before a second model is
    asked, and without one no second model is. Raises ``ValueError`` when the
    run, the identity, the request and the context are not of one run, or
    ``tries`` is not 1 or 2. A model the dispatch rule refuses then is not
    asked and does not count; after a model gave no claim, only a registered
    fallback of it is asked. A model that cannot be asked, or answers outside
    the contract, counts. A question larger than the bound (``fits``) is asked
    of nobody. With ``tokens``, the most a question's dispatch may read and
    write, a model the question as handed is larger than for, once the limits
    are sized to it (``route.sized``), is passed over: it was not asked, so it
    is no try and nothing falls back from it.
    """
    return _asked(run, identity, context, request, ask, use_mode, None, refresh, tries, tokens)


def judge(
    run: RunConfiguration,
    identity: RunIdentity,
    context: TaskContext,
    request: TaskRequest,
    ask: Ask,
    *,
    use_mode: UseMode,
    subject: ContextItem,
    refresh: Refresh | None = None,
    tries: int = TRIES,
    tokens: Tokens | None = None,
) -> Judged:
    """A classifier's word on a plan or a diff admitted for this run (``context.admit``).

    Asked as ``classify`` asks, with the subject shown beside the context.
    Raises ``ValueError`` when the subject was not admitted for this run.
    """
    if subject_of(context, subject) is None:
        raise ValueError("a subject is judged as an item admitted for this run")
    claim = _asked(run, identity, context, request, ask, use_mode, subject, refresh, tries, tokens)
    return Judged(identity.run_id, subject, claim)


def _asked(
    run: RunConfiguration,
    identity: RunIdentity,
    context: TaskContext,
    request: TaskRequest,
    ask: Ask,
    use_mode: UseMode,
    subject: ContextItem | None,
    refresh: Refresh | None,
    tries: int,
    tokens: Tokens | None,
) -> ModelRiskClaim | None:
    bound(run, identity, request, context)
    if not 1 <= tries <= TRIES:
        raise ValueError(f"a classification asks one model, or two: {tries}")
    consent = request.budget is not None and request.budget.max_cost_usd > 0
    asked = 0
    failed: str | None = None
    stale = False
    for model in candidates(run, context):
        if asked >= tries:
            break
        if asked or stale:
            # The first may have taken a while, or have been passed over under terms newer
            # than the run's: the next is decided on the run as it is now.
            now = refresh() if refresh is not None else None
            if now is None:
                break
            bound(now, identity, request, context)
            run, stale = now, False
        refused = run.dispatch_refusal(
            model,
            Role.CLASSIFIER,
            sensitivity=context.eligibility.max_sensitivity,
            use_mode=use_mode,
            replaces=failed,
            consent=consent,
        )
        if refused is not None:
            continue
        if subject is not None and withheld(run, context):
            # A plan or a diff may repeat what it was made from; once part of that is
            # no longer granted, what the subject shows is not known to be granted.
            return None
        question = shown(run, context, request, model, subject=subject)
        if not fits(question, context):
            return None
        if tokens is not None:
            room = sized(limits(run.terms, model), tokens.input, tokens.output)
            if room is None or handed(question) > room.input:
                # Every byte may be a token: more than its dispatch may read on this model.
                continue
        try:
            answer = ask(model, question, failed)
        except Exception:
            # A model that could not be asked gave no claim. Which way it failed is the
            # dispatch's to record; here it is one answer fewer.
            answer = None
        if isinstance(answer, Unfit):
            # Too large for it under terms that changed since the run was refreshed.
            stale = True
            continue
        asked += 1
        claim = read(answer, model)
        if claim is not None:
            return claim
        failed = model
    return None
