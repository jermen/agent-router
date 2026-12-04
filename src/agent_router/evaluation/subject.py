"""What answers a case: the corpus's own reference, or a program that asks a model.

The router has no adapter of its own yet (TCD-64, TCD-65). Until it has, a
model is asked by a program the operator names: it is handed one
``EvalRequest`` on its standard input and prints one ``EvalReply``. What the
program is, where it sends the request and with which credential is the
operator's, and so is the claim that it asked the model the registry names.
"""

from __future__ import annotations

import contextlib
import json
import os
import selectors
import signal
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, Protocol

from pydantic import ValidationError

from agent_router.contracts.base import Cost
from agent_router.contracts.evaluation import (
    CONTROL_ADAPTER,
    EvalAnswer,
    EvalPatch,
    EvalReply,
    EvalRequest,
    EvalRole,
)
from agent_router.contracts.plan import PlanProposal
from agent_router.contracts.review import ReviewOpinion
from agent_router.contracts.risk import ModelRiskClaim

from .corpus import Corpus, given

Failure = Literal["timeout", "invalid_output", "refused", "error"]

#: What a program may print. An answer is a document, not a stream.
MAX_REPLY_BYTES = 4 * 1024 * 1024
UNKNOWN = Cost(basis="unknown")


@dataclass(frozen=True)
class Described:
    """What is asked, as the observations will name it."""

    #: The model's ID in the registry.
    model: str
    #: The model as its provider names it.
    model_name: str
    adapter: str
    adapter_version: str
    registry_version: str | None = None
    policy_version: str | None = None


@dataclass(frozen=True)
class Reply:
    answer: EvalAnswer | None = None
    failure: Failure | None = None
    cost: Cost = UNKNOWN
    input_tokens: int | None = None
    output_tokens: int | None = None
    attempts: int = 1


class Subject(Protocol):
    #: Whether a case leaves the machine when this is asked. A run asks such a
    #: subject only when it is told what the subject may be sent.
    sends: bool

    @property
    def described(self) -> Described: ...

    def ask(self, request: EvalRequest) -> Reply: ...


def read_answer(role: EvalRole, document: Mapping[str, Any], you: str) -> EvalAnswer | None:
    """An answer in the contract of its role, or ``None`` when it is not in it.

    A classifier's answer names the model that gave it. One that names another
    is not this model's answer.
    """
    try:
        if role == "classifier":
            claim = ModelRiskClaim.parse(dict(document))
            return EvalAnswer(claim=claim) if claim.model == you else None
        if role == "planner":
            return EvalAnswer(plan=PlanProposal.parse(dict(document)))
        if role == "implementer":
            return EvalAnswer(patch=EvalPatch.parse(dict(document)))
        return EvalAnswer(opinion=ReviewOpinion.parse(dict(document)))
    except (ValidationError, ValueError, TypeError):
        return None


class Reference:
    """Answers every case with the answer its author wrote. Asks nobody.

    What it shows is about the corpus, not about a model: that every case can
    be passed, and that the judge passes what the author calls right.
    """

    MODEL = "reference"
    sends = False

    def __init__(self, corpus: Corpus) -> None:
        self._answers = {
            given(case, corpus.files(case)).content_digest(): case.reference
            for case in corpus.cases.values()
        }
        self._described = Described(
            model=self.MODEL,
            model_name="the corpus's own answers",
            adapter=CONTROL_ADAPTER,
            adapter_version=corpus.manifest.version,
        )

    @property
    def described(self) -> Described:
        return self._described

    def ask(self, request: EvalRequest) -> Reply:
        answer = self._answers.get(request.input.content_digest())
        if answer is None:
            return Reply(failure="error")
        if answer.claim is not None:
            # The author wrote the claim before anybody knew who would be asked.
            answer = EvalAnswer(claim=answer.claim.model_copy(update={"model": request.you}))
        return Reply(answer=answer, cost=Cost(basis="measured", usd=Decimal(0)))


class Command:
    """Asks through a program: one request in, one reply out.

    The program runs with the environment it is started from, since it is the
    operator's and holds what it needs to reach a model. Nothing of the router
    is added to it. What it writes to its error output goes where this
    process's goes and into no observation.

    It has a time and a size: after ``timeout_s`` seconds, or once it has
    printed more than ``MAX_REPLY_BYTES``, it is ended with everything it
    started, and no more of what it prints is read.
    """

    sends = True

    def __init__(self, argv: Sequence[str], described: Described, *, timeout_s: float) -> None:
        if not argv:
            raise ValueError("a command has a program")
        if described.adapter == CONTROL_ADAPTER:
            # Or a model's result would be read as the corpus's own answers, and count
            # for nothing whatever it shows.
            raise ValueError(f"'{CONTROL_ADAPTER}' names the corpus's own answers and no program")
        self._argv = tuple(argv)
        self._described = described
        self._timeout = timeout_s

    @property
    def described(self) -> Described:
        return self._described

    def ask(self, request: EvalRequest) -> Reply:
        try:
            process = subprocess.Popen(
                self._argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                start_new_session=True,
                bufsize=0,
            )
        except OSError:
            return Reply(failure="error")
        try:
            printed, ended = _exchange(process, request.canonical_json().encode(), self._timeout)
        except BaseException:
            _end(process)
            raise
        if ended is not None:
            _end(process)
            return Reply(failure=ended)
        _closed(process)
        if process.returncode != 0:
            return Reply(failure="error")
        try:
            reply = EvalReply.parse(json.loads(printed))
        except (ValidationError, ValueError, TypeError, RecursionError):
            # The program's fault, not the model's: it did not say what the model answered.
            return Reply(failure="error")
        spent = {
            "cost": reply.cost or UNKNOWN,
            "input_tokens": reply.input_tokens,
            "output_tokens": reply.output_tokens,
            "attempts": reply.attempts,
        }
        if reply.failure is not None:
            return Reply(failure=reply.failure, **spent)  # type: ignore[arg-type]
        # A list, a sentence or ``null`` is what the model gave, and it is no answer. It
        # was paid for.
        answer = (
            read_answer(request.input.role, reply.answer, request.you)
            if isinstance(reply.answer, dict)
            else None
        )
        if answer is None:
            return Reply(failure="invalid_output", **spent)  # type: ignore[arg-type]
        return Reply(answer=answer, **spent)  # type: ignore[arg-type]


def _exchange(
    process: subprocess.Popen[bytes], sent: bytes, limit_s: float
) -> tuple[bytes, Literal["timeout", "error"] | None]:
    """Hand a program its request and read what it prints, within a time and a size.

    Returns what it printed, and why the exchange was given up when it was:
    the time ran out, or more was printed than a reply may be. Read as it
    comes and not at the end: a program that prints without end would
    otherwise be held in memory whole before anybody looked at its size.
    """
    deadline = time.monotonic() + limit_s
    into, out = process.stdin, process.stdout
    assert into is not None and out is not None
    os.set_blocking(into.fileno(), False)
    os.set_blocking(out.fileno(), False)
    printed = bytearray()
    left = memoryview(sent)
    with selectors.DefaultSelector() as waiting:
        waiting.register(out, selectors.EVENT_READ)
        waiting.register(into, selectors.EVENT_WRITE)
        while waiting.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return bytes(printed), "timeout"
            for ready, _ in waiting.select(remaining):
                if ready.fileobj is into:
                    try:
                        left = left[os.write(into.fileno(), left[:65536]) :]
                    except BlockingIOError:
                        continue
                    except OSError:
                        # It reads no more. What it prints is still its reply.
                        left = left[:0]
                    if not left:
                        waiting.unregister(into)
                        with contextlib.suppress(OSError):
                            into.close()
                    continue
                try:
                    chunk = os.read(out.fileno(), 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    waiting.unregister(out)
                    continue
                printed += chunk
                if len(printed) > MAX_REPLY_BYTES:
                    return bytes(printed), "error"
    # It has closed what it prints to. The rest of its time is for it to end.
    try:
        process.wait(max(0.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        return bytes(printed), "timeout"
    return bytes(printed), None


def _closed(process: subprocess.Popen[bytes]) -> None:
    for pipe in (process.stdin, process.stdout):
        if pipe is not None:
            with contextlib.suppress(OSError):
                pipe.close()


def _end(process: subprocess.Popen[bytes]) -> None:
    """End a program and whatever it started, and wait until it is gone."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        process.kill()
    _closed(process)
    process.wait()
