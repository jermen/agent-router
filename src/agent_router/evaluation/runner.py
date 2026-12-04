"""Asking a subject the cases of a corpus, and keeping what it answered.

Observations are kept one a line in a file the operator names. A run adds to
it and asks nothing that is already there, so a run that was interrupted is
gone on with by starting it again, and nothing is asked twice.

The file is opened once, before anything is asked, and held for the run
(``Store``): what is there is read and what is asked is added through that
one opening, and a second run into the same file is refused while the first
one goes on. A run does not find out that it has nowhere to write after it
has paid for an answer, and two runs do not pay for the same answer.

A file is read when no run holds it, and not while one does (``Busy``): what
a run has written is in the file for good only once the run says so, and a
line that is whole may still be taken back. A result is counted from what
stays. A run that begins while the file is being read waits for that reading
and is not kept waiting by the next: from the moment a run holds the file's
name, whoever comes to read is turned away.

A model is asked a case only when it may receive what the case holds
(``sensitivity``): a case it may not have is left out and counted, never sent.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import shlex
import stat
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import TracebackType
from typing import Literal, Self

from pydantic import ValidationError

from agent_router.basics import DECIMAL
from agent_router.contracts.base import Sensitivity, sensitivity_rank
from agent_router.contracts.evaluation import (
    EvalCase,
    EvalObservation,
    EvalPins,
    EvalRequest,
    EvalRole,
    EvalThresholds,
    EvalUsage,
)

from . import judge, prompts
from .corpus import Corpus, given
from .subject import Subject

Arm = Literal["baseline", "candidate"]


class StoreError(Exception):
    """A file of observations that cannot be read as one."""


class Busy(StoreError):
    """A file a run is adding to. To be read when the run has ended: ask again then."""


class Refused(Exception):
    """A run whose answers could not be used, said before anything is asked."""


#: How often, and how long each time, a run that begins waits for a file somebody is
#: reading: a read holds the file for a moment.
_TRIES, _PAUSE = 20, 0.05


def _own(handle: int, name: str) -> None:
    """Refuse what is not a plain file of this user alone.

    Observations hold what a model said about a corpus, which is as
    sensitive as the corpus is, and a result is counted from them: a file
    somebody else can write is a result somebody else can make.
    """
    found = os.fstat(handle)
    if (
        not stat.S_ISREG(found.st_mode)
        or found.st_uid != os.geteuid()
        or stat.S_IMODE(found.st_mode) & 0o077
    ):
        raise StoreError(f"{name} is not a file of this user alone (a plain file, yours, mode 600)")


def _opened(path: Path, flags: int) -> int:
    """Open the file itself: not what a link at its name points to, and never a pipe to wait at."""
    try:
        handle = os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, 0o600)
    except FileNotFoundError:
        # The caller's to say: a file to read that is not there holds nothing.
        raise
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise StoreError(
                f"{path.name} is not a file of this user alone (a plain file, yours, mode 600)"
            ) from None
        raise StoreError(
            f"{path.name} cannot be opened: {error.strerror or type(error).__name__}"
        ) from None
    try:
        _own(handle, path.name)
    except BaseException:
        os.close(handle)
        raise
    return handle


def _all(handle: int) -> bytes:
    os.lseek(handle, 0, os.SEEK_SET)
    parts: list[bytes] = []
    while chunk := os.read(handle, 1 << 20):
        parts.append(chunk)
    return b"".join(parts)


def _typed(path: Path) -> str:
    """A file's path as it was given, the way a shell takes it as one word that names a file."""
    text = str(path)
    # A name that begins with a dash would be read as an option by what it is handed to.
    return shlex.quote(text if not text.startswith("-") else f"./{text}")


def _parsed(path: Path, raw: bytes) -> list[EvalObservation]:
    """The observations of a file's content. Raises ``StoreError`` for a file that is not one.

    A line that is no observation is an error and not passed over: a result
    counted over the lines that happened to be readable is not a result.

    What is said of a file that a stopped run left names the file as it was
    given, so that a command copied from the message changes that file,
    from where the first command was typed.
    """
    name, typed = path.name, _typed(path)
    if raw and not raw.endswith(b"\n"):
        # Said first, and as what it is: every line before it may be a good one.
        whole = raw.rfind(b"\n") + 1
        try:
            last: EvalObservation | None = EvalObservation.parse(json.loads(raw[whole:]))
        except (ValidationError, ValueError, RecursionError):
            last = None
        if last is not None:
            # All of the answer is there, and only the end of its line is not: a run was
            # stopped between the two. Nothing is lost unless it is cut off.
            raise StoreError(
                f"{name}: the last line has no end. What is there reads as a whole "
                f"observation (the answer of {last.pins.model} to '{last.case}' "
                f"#{last.repetition}): a run was stopped just before it had written the end "
                f"of the line. Add the end and the answer is kept (printf '\\n' >> {typed}). "
                f"Or cut it off (truncate -s {whole} {typed}) and it is asked again"
            )
        raise StoreError(
            f"{name}: the last line was cut short. A run was stopped while it wrote an answer, "
            f"and that answer is lost. The {whole} byte(s) before it are whole lines: cut the "
            f"file back to them (truncate -s {whole} {typed}) and ask again"
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise StoreError(f"{name} cannot be read") from None
    found: list[EvalObservation] = []
    # A line ends at a newline and at nothing else: an answer may hold any other sign a
    # text can, a line separator of another alphabet included, and is still one line.
    for number, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        try:
            found.append(EvalObservation.parse(json.loads(line)))
        except (ValidationError, ValueError, RecursionError):
            raise StoreError(f"{name}, line {number}: not an observation") from None
    return found


def _shared(handle: int, path: Path) -> None:
    """Hold a file against a run for as long as it is read. Raises ``Busy`` while a run has it.

    And while a run waits for it. A run holds its file's name (``<name>.lock``)
    before it has the file, and waits for whoever reads the file at that
    moment (``Store``). The name is asked for first here, and let go of once
    the file is held: a reading that began before the run is waited for by
    it, and one that comes after is turned away, so readings that keep
    coming do not keep a run from its file.
    """
    name = path.name
    busy = Busy(
        f"{name} is being added to by a run, and is read when the run has ended: an "
        "answer the run is writing down now is not in the file for good yet. Ask "
        "again then, or stop the run (started again, it asks nothing twice)"
    )
    try:
        gate = _opened(path.with_name(name + ".lock"), os.O_RDONLY)
    except FileNotFoundError:
        gate = -1  # No run was begun at this name, so none holds it.
    try:
        for held in (gate, handle):
            if held < 0:
                continue
            try:
                fcntl.flock(held, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError as error:
                if error.errno in (errno.EWOULDBLOCK, errno.EACCES):
                    raise busy from None
                raise StoreError(
                    f"{name} cannot be held while it is read on this file system"
                ) from None
    finally:
        if gate >= 0:
            os.close(gate)


def owned(path: Path) -> bytes:
    """What is in a file of this user alone. Raises ``StoreError`` for any other file.

    For what a result is made of beside the observations (what people made
    of the answers): a file somebody else can write is a result somebody
    else can make.
    """
    try:
        handle = _opened(path, os.O_RDONLY)
    except FileNotFoundError:
        raise StoreError(f"{path.name} is not there") from None
    try:
        return _all(handle)
    except OSError:
        raise StoreError(f"{path.name} cannot be read") from None
    finally:
        os.close(handle)


def read(path: Path) -> list[EvalObservation]:
    """Every observation of a file, in its order. A file that is not there holds none.

    The file is one of this user alone, as for writing: a result is counted
    from what is read here.

    Read while no run holds it or waits for it, and held against a run for
    as long as the reading takes. While a run holds it ``Busy`` is raised and
    nothing is read: a run writes a line and then has it put on disk, and a
    line that is whole in the file is taken back when that fails. Whoever
    counted it would have counted an answer that is not there afterwards. So
    what is read is what no run can take back any more, and half a line at
    the end of it is what a stopped run left: an error that says so.
    """
    try:
        handle = _opened(path, os.O_RDONLY)
    except FileNotFoundError:
        return []
    try:
        _shared(handle, path)
        raw = _all(handle)
    except OSError:
        raise StoreError(f"{path.name} cannot be read") from None
    finally:
        # Let go of before it is made sense of: a run that begins now waits for the
        # reading and not for the parsing.
        os.close(handle)
    return _parsed(path, raw)


class Store:
    """A file of observations, for as long as a run adds to it.

    Made for its user alone when it is not there. One that is there and is
    another user's, open to others, a link or no plain file is not opened.

    Opened once. What is read and what is added goes through that opening, so
    both are of one file whatever happens to its name meanwhile; and when the
    name stops meaning this file (it was moved away or another was put in its
    place) the run is told after the question it was asking, and before the
    next, and asks nothing more: observations in a file nobody will read are
    answers paid for and lost.

    Held against another run, and against being read, for as long as it is
    open, twice. The file is
    held, against a run that reaches it by another name. And its name is
    held, by a file of its own beside it (``<name>.lock``) that stays where
    it is: a second run at the same name is refused also when the file of
    observations was moved away under the first, where each would otherwise
    hold a different file and both would ask the same questions. The lock
    file is empty and is left there. A file system that cannot do this is
    not written to.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = self._handle = -1
        if path.is_dir():
            raise StoreError(
                f"{path.name or path} is a directory: observations are added to a file"
            )
        try:
            # The name first: from here on whoever comes to read is turned away
            # (``_shared``). A reader holds the name for the moment between two calls.
            self._lock = self._held(
                path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, tries=_TRIES
            )
            # Whoever reads the file now holds it for as long as that takes, and is waited for.
            self._handle = self._held(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, tries=_TRIES)
        except BaseException:
            self.close()
            raise

    def _held(self, path: Path, flags: int, tries: int = 1) -> int:
        """Open a file and hold it against another run. Raises ``StoreError``.

        The opening is this function's until it is handed back: whatever
        ends the waiting, an interruption included, closes it.
        """
        name = self._path.name
        try:
            handle = _opened(path, flags)
        except FileNotFoundError:
            raise StoreError(f"{name} cannot be opened: its directory is not there") from None
        try:
            for left in reversed(range(tries)):
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return handle
                except OSError as error:
                    if error.errno not in (errno.EWOULDBLOCK, errno.EACCES):
                        raise StoreError(
                            f"{name} cannot be held against another run on this file system"
                        ) from None
                    if left:
                        _wait(_PAUSE)
            said = self._in_use(handle, tries)
            if said is None:
                return handle
            raise StoreError(said)
        except BaseException:
            os.close(handle)
            raise

    def _in_use(self, handle: int, tries: int) -> str | None:
        """Who has a file this run could not get: said as what it is, and no more than is known.

        What is known is who has it now, and not who had it all along: one that held it
        for itself may have let go just now. Then nobody has it for themselves and it is
        tried once more, and ``None`` is that this run has it after all. When that try
        fails, the file is in use and by whom is not known: a reader, or a run that took
        it as this one let its shared hold go.
        """
        name = self._path.name
        # The question itself not answered, now or once more: that is not "a run has it".
        unknown = (
            f"{name} was in use each time this run tried it "
            f"({tries} tries over {tries * _PAUSE:g} s), "
            "and by what cannot be asked on this file system: nothing was asked"
        )
        try:
            # Shared with whoever has it: then nobody holds it for themselves, as a run does.
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno not in (errno.EWOULDBLOCK, errno.EACCES):
                return unknown
            return (
                f"{name} is being added to by another run: two runs into one file would "
                "ask the same questions twice"
            )
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return None
        except OSError as error:
            if error.errno not in (errno.EWOULDBLOCK, errno.EACCES):
                return unknown
        # Somebody has it, and who cannot be said: the shared hold is given up before the
        # file is had for this run alone, and a run may have taken it in that moment.
        return (
            f"{name} was in use each time this run tried it "
            f"({tries} tries over {tries * _PAUSE:g} s), "
            "and still is: nothing was asked, begin the run again"
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        for handle in (self._handle, self._lock):
            if handle >= 0:
                os.close(handle)
        self._lock = self._handle = -1

    def read(self) -> list[EvalObservation]:
        return _parsed(self._path, _all(self._handle))

    def named(self) -> None:
        """Raise ``StoreError`` unless the file's name still means the file that is open."""
        mine = os.fstat(self._handle)
        try:
            there = os.stat(self._path, follow_symlinks=False)
        except OSError:
            there = None
        if there is None or (there.st_dev, there.st_ino) != (mine.st_dev, mine.st_ino):
            raise StoreError(
                f"{self._path.name} is not the file this run began with any more: it was moved "
                "or replaced, and nothing more is asked"
            )

    def append(self, observation: EvalObservation) -> None:
        """Add one observation, and have it on disk before going on.

        Whole or not at all. A write may take a part of what it is given, and
        is asked for the rest. When the rest cannot be written the file is
        put back to where it ended before: half a line at the end makes every
        observation before it unreadable too, and those were paid for.
        ``StoreError`` then says which answer was lost. The same when the
        run is interrupted (Ctrl-C): the interruption is passed on once the
        file is in order, which is decided by what is in the file and not
        by how far the writing was known to have come. A line that is all
        there is kept, since its answer was paid for; anything less is cut
        off. What cannot be caught (a kill, the power) leaves the half
        line, which ``read`` names as that.
        """
        line = (observation.canonical_json() + "\n").encode()
        before = os.fstat(self._handle).st_size
        written = 0
        try:
            while written < len(line):
                took = os.write(self._handle, line[written:])
                if took <= 0:
                    raise OSError(errno.EIO, "nothing was written")
                written += took
            os.fsync(self._handle)
        except BaseException as error:
            # Also what is no error of the file: Ctrl-C leaves half a line as a full disk
            # does. Where it struck says little: a write may have put the whole line into
            # the file and been interrupted before it said so. The file is asked. A line
            # that is all there is kept, and put on disk: it was paid for.
            kept = False
            if not isinstance(error, OSError):
                try:
                    kept = os.pread(self._handle, len(line) + 1, before) == line
                    if kept:
                        os.fsync(self._handle)
                except OSError:
                    kept = False
            left = ""
            if not kept:
                try:
                    os.ftruncate(self._handle, before)
                    os.fsync(self._handle)
                    left = "the file ends where it ended before"
                except OSError:
                    left = "the file may end in half a line, which has to be cut off by hand"
            if not isinstance(error, OSError):
                # Passed on as it came, once the file is in order.
                raise
            raise StoreError(
                f"{self._path.name}: the answer of {observation.pins.model} to "
                f"'{observation.case}' #{observation.repetition} could not be written "
                f"({error.strerror or type(error).__name__}) and is lost; {left}"
            ) from None


def _wait(seconds: float) -> None:
    time.sleep(seconds)


def append(path: Path, observation: EvalObservation) -> None:
    """Add one observation to a file, outside a run."""
    with Store(path) as store:
        store.append(observation)


def place(
    corpus: Corpus, thresholds: EvalThresholds, observation: EvalObservation
) -> Literal["foreign", "early", "counted"]:
    """What a result under these thresholds makes of an observation, before it is judged.

    ``foreign``: of another corpus, other thresholds, a case that is not this
    one any more, or a repetition nobody asks for. ``early``: dated before
    the day the thresholds were written down. Neither is counted anywhere.
    One rule for the report and for the run that resumes: what a report would
    pass over is not an answer a run already has.
    """
    why = uncounted(corpus, thresholds, observation)
    if why is None:
        return "counted"
    return "early" if why == EARLY else "foreign"


#: What counts is written down before anything is measured.
EARLY = "dated before the thresholds"


def uncounted(
    corpus: Corpus, thresholds: EvalThresholds, observation: EvalObservation
) -> str | None:
    """Why a result under these thresholds does not count an observation. None: it does."""
    case = corpus.cases.get(observation.case)
    if observation.pins.corpus_digest != corpus.digest:
        return "of another corpus"
    if observation.pins.thresholds_digest != thresholds.content_digest():
        return "asked under other thresholds"
    if (
        case is None
        or case.content_digest() != observation.case_digest
        or case.role != observation.role
    ):
        return "of a case that is not this corpus's"
    if observation.repetition > thresholds.repetitions:
        return "a repetition the thresholds do not ask for"
    if observation.at.date() < thresholds.recorded_on:
        return EARLY
    return None


def key(observation: EvalObservation) -> tuple[str, str, str, int]:
    """What an observation is an observation of: who, in which arm, which case, which time."""
    return (
        observation.arm,
        observation.pins.content_digest(),
        observation.case_digest,
        observation.repetition,
    )


@dataclass(frozen=True)
class Outcome:
    asked: int
    #: Already in the file, and not asked again.
    kept: int
    #: Cases the subject may not receive. Never sent.
    withheld: tuple[str, ...]
    #: Why the run ended before everything was asked.
    stopped: str | None = None
    #: Cases the run was about, the withheld ones among them. None: nothing was chosen.
    chosen: int = 0


def pins(corpus: Corpus, thresholds: EvalThresholds, subject: Subject) -> EvalPins:
    described = subject.described
    return EvalPins(
        corpus=corpus.manifest.version,
        corpus_digest=corpus.digest,
        thresholds_digest=thresholds.content_digest(),
        model=described.model,
        registry_version=described.registry_version,
        model_name=described.model_name,
        adapter=described.adapter,
        adapter_version=described.adapter_version,
        prompt_digest=prompts.digest(),
        policy_version=described.policy_version,
    )


def request(corpus: Corpus, case_id: str, you: str) -> EvalRequest:
    case = corpus.cases[case_id]
    return EvalRequest(
        contract_version="1",
        you=you,
        instructions=prompts.INSTRUCTIONS[case.role],
        answer_schema=prompts.schema(case.role),
        input=given(case, corpus.files(case)),
    )


def run(
    corpus: Corpus,
    thresholds: EvalThresholds,
    subject: Subject,
    *,
    arm: Arm,
    store: Path,
    clock: Callable[[], datetime],
    may_receive: Sensitivity | None,
    roles: Collection[EvalRole] | None = None,
    cases: Collection[str] | None = None,
    budget: Decimal | None = None,
    limit: int | None = None,
    timer: Callable[[], float] = time.monotonic,
    said: Callable[[str], None] = lambda line: None,
) -> Outcome:
    """Ask what has not been asked yet, each case as often as the thresholds say.

    ``may_receive`` is the most sensitive data the subject may be sent;
    ``None`` is for a subject nothing is sent to (``Subject.sends``), and
    for no other: there is no default for what a model may be sent, here as
    little as on the command line. ``budget`` ends the run once the known
    cost of what this run asked has reached it: what a call costs is known
    after it, so the last one may go beyond. ``limit`` ends it after that
    many questions.

    An answer is already there when the file holds one a report would count:
    one dated before the thresholds is not, and is asked for again. Raises
    ``Refused``, before anything is asked, when what would be asked could
    not be used: on a day before the thresholds' own, or into a file that
    holds answers of this model to a request this version does not hand
    over. A result with those in it qualifies nothing, whatever is added.
    Raises ``judge.Unsound``, as early, for a corpus that does not judge its
    own answers as its authors did.

    Raises ``StoreError`` when the file's name stopped meaning the file the
    run holds, also when every answer was there already and nothing was
    asked: a run does not end well over a file that is not where it says.
    """
    if may_receive is None and subject.sends:
        raise ValueError("a subject that is sent cases is asked only with what it may be sent")
    # Its answers would be scored by rules that are known to be wrong, and a corpus that
    # is put right is another corpus, which those answers are not of.
    judge.held(corpus)
    pinned = pins(corpus, thresholds, subject)
    chosen = _chosen(corpus, roles, cases)
    if clock().date() < thresholds.recorded_on:
        raise Refused(
            f"the thresholds are dated {thresholds.recorded_on.isoformat()}, and that day has "
            "not come: an answer taken before it is not counted, so none is asked for"
        )
    asked = kept = 0
    spent = Decimal(0)
    withheld: list[str] = []
    # Before anything is asked: a run that cannot keep an answer does not pay for one.
    with Store(store) as held:
        whose = (arm, pinned.content_digest())
        there: set[tuple[str, str, str, int]] = set()
        asks: dict[str, str] = {}
        another_way = 0
        for row in held.read():
            if (row.arm, row.pins.content_digest()) != whose:
                continue
            if place(corpus, thresholds, row) != "counted":
                # As good as not there: a report passes it over.
                continue
            if row.case not in asks:
                asks[row.case] = request(corpus, row.case, pinned.model).content_digest()
            another_way += row.request_digest != asks[row.case]
            there.add(key(row))
        if another_way:
            raise Refused(
                f"{store.name} holds {another_way} answer(s) of this model to a request this "
                "version does not hand over. A result with them in it qualifies nothing, "
                "whatever is added: ask into a fresh file"
            )

        def ended(why: str | None = None) -> Outcome:
            # Also when nothing was asked: what was read is in the file that is open, and
            # the name the caller was given has to mean that file.
            held.named()
            return Outcome(asked, kept, tuple(withheld), why, len(chosen))

        for case in chosen:
            if may_receive is not None and sensitivity_rank(case.sensitivity) > sensitivity_rank(
                may_receive
            ):
                withheld.append(case.id)
                continue
            digest = case.content_digest()
            for repetition in range(1, thresholds.repetitions + 1):
                if (arm, pinned.content_digest(), digest, repetition) in there:
                    kept += 1
                    continue
                if limit is not None and asked >= limit:
                    return ended(f"{limit} question(s) were asked")
                if budget is not None and spent >= budget:
                    return ended("the budget of this run is spent")
                held.named()
                handed = request(corpus, case.id, pinned.model)
                started = timer()
                reply = subject.ask(handed)
                duration = max(0, round((timer() - started) * 1000))
                observation = EvalObservation(
                    contract_version="1",
                    case=case.id,
                    case_digest=digest,
                    role=case.role,
                    arm=arm,
                    repetition=repetition,
                    pins=pinned,
                    request_digest=handed.content_digest(),
                    at=clock(),
                    usage=EvalUsage(
                        cost=reply.cost,
                        input_tokens=reply.input_tokens,
                        output_tokens=reply.output_tokens,
                        duration_ms=duration,
                        attempts=reply.attempts,
                    ),
                    answer=reply.answer,
                    failure=reply.failure,
                )
                # Kept in the file that is open, whatever its name means by now: an answer
                # that was paid for is written down before anything is said about names.
                held.append(observation)
                asked += 1
                # Summed as the report sums: the budget stops a run where its report says.
                spent = DECIMAL.add(spent, reply.cost.usd or Decimal(0))
                said(f"{case.id} #{repetition}: {reply.failure or 'answered'}")
                # Now, and not at the next question: the run may end before there is one
                # (a limit, a budget, the last case), and would say nothing of an answer
                # that is in a file nobody will read.
                held.named()
        return ended()


def _chosen(
    corpus: Corpus, roles: Collection[EvalRole] | None, cases: Collection[str] | None
) -> list[EvalCase]:
    unknown = sorted(set(cases or ()) - set(corpus.cases))
    if unknown:
        raise StoreError(f"the corpus has no case {', '.join(unknown)}")
    return [
        case
        for name, case in sorted(corpus.cases.items())
        if (roles is None or case.role in roles) and (cases is None or name in cases)
    ]


def merged(files: Sequence[Path]) -> list[EvalObservation]:
    """The observations of several files, in the order the files are given."""
    return [observation for path in files for observation in read(path)]
