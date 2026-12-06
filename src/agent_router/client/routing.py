"""From a prompt that asked for routing to the router, and from its answer to the session.

``hook`` decides that a prompt asks for routing. Everything after that is
here: the request is built from what the person typed and from where they
typed it, it is handed to the supervisor of this installation, and the answer
is put in the words the session and the person read.

Nothing of the request is the model's. The mode is the phrase's, the task is
the text after it, the budget is an amount typed with the command, the project
is the one the working directory lies in (or none, left to the router, where it
lies in none), and the caller is whoever the
supervisor finds at the other end of its socket. The session's model first
hears of the task when it is told the run that has it.

A request that was sent and not answered is not "not routed". The router may
have it. The hook asks the same router again with the same key while it has
time, and when the time is up it says what it does not know and how to find
out (``Handoff``). Only the router's receipt for the request ends that: a later
refusal is about the later asking. And it does not end with the process: a
request is noted before it is sent (``notes``), so the hook run again for the
same prompt starts from what the earlier run left, not from nothing.

The installation is found once, when the prompt is recognized, and everything
that is asked or printed afterwards names it by its absolute directory, and
the router by the name it greeted with. A command printed here means the same
router in whatever shell it is run.
"""

from __future__ import annotations

import contextlib
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from ..config import PROJECT_FILE
from ..contracts.api import ErrorCode, RouterError, SubmitResponse
from ..contracts.task import TaskRequest
from ..interface import Refused, Tasks, Unanswered, Unsent, invalid, refusal
from ..interface.wire import directory as located
from ..interface.wire import supervisor
from .activation import Activation
from .again import command_line as command_line
from .again import for_event
from .again import key_for as key_for
from .again import replay as replay_of
from .again import typed as typed_command
from .again import typed_as as typed_as
from .again import workdir as workdir
from .hook import UNKNOWN as UNKNOWN
from .hook import Options, asking, sent_nothing, stop, tell
from .notes import Busy, Note, Said, Unreadable

#: A project definition is a few lines. More than this is not read.
_MAX_PROJECT_FILE = 256 * 1024


def _dangling(definition: Path) -> bool:
    """Whether a project file that cannot be opened is there all the same: it, or the
    directory it is in, is a link that leads nowhere. Nothing there is no project; a link
    there is one that cannot be read."""
    if os.path.lexists(definition):
        return True
    holder = definition.parent
    return os.path.lexists(holder) and not os.path.exists(holder)


def _in_repository(directory: Path) -> bool:
    """Whether a directory is or lies in a checkout, by a ``.git`` of any kind at or above."""
    return any(os.path.lexists(place / ".git") for place in (directory, *directory.parents))


def project_of(cwd: str) -> str | None:
    """The project a working directory lies in: the nearest ``.agent-router/project.yaml``.

    It only selects. The router reads the project's documents itself, from the
    commit the run starts from or the operator's directory, and decides whether
    this caller may use the project and the directory (``Configuration.pin``).
    The directories looked in are those of the working directory's real path,
    links resolved, as the router resolves it: a link to a checkout finds the
    checkout's project, not one above the link. Above the top of the checkout
    it starts in, only a directory in no repository is looked in (an operator's,
    ADR 0019): a file of an enclosing repository is not this checkout's. ``None``
    where there is none: the router takes the project a binding names, or its
    default (ADR 0024).
    Raises ``Refused`` for a file that names no project or cannot be read.
    """
    try:
        start = Path(os.path.realpath(cwd))
    except OSError:
        start = Path(cwd)
    left = False  # whether the search has passed the top of the checkout it started in
    for directory in (start, *start.parents):
        if left and _in_repository(directory):
            # Another repository's file says nothing of this checkout: the router selects.
            return None
        left = left or os.path.lexists(directory / ".git")
        definition = directory / PROJECT_FILE
        try:
            with open(definition, "rb") as handle:
                text = handle.read(_MAX_PROJECT_FILE + 1)
        except (FileNotFoundError, NotADirectoryError):
            if not _dangling(definition):
                continue
            raise refusal(
                ErrorCode.INVALID_CONFIGURATION,
                f"{PROJECT_FILE} of this directory is a link that leads nowhere",
            ) from None
        except OSError:
            # Whether this directory is in a project is not known: leaving the project out
            # would let the router choose for a person who may be in one.
            raise refusal(
                ErrorCode.INVALID_CONFIGURATION,
                f"{PROJECT_FILE} of this directory cannot be read",
            ) from None
        try:
            document = yaml.safe_load(text) if len(text) <= _MAX_PROJECT_FILE else None
        except yaml.YAMLError:
            document = None
        name = document.get("project") if isinstance(document, dict) else None
        if not isinstance(name, str):
            raise refusal(
                ErrorCode.INVALID_CONFIGURATION,
                f"{PROJECT_FILE} of this directory does not name its project",
            )
        return name
    return None


def request(
    found: Activation,
    *,
    cwd: object,
    client: str,
    key: str,
    version: str = "unknown",
    bundle_version: str | None = None,
) -> TaskRequest:
    """The request a command becomes. Raises ``Refused`` when it cannot be one.

    ``cwd`` is where the person asked, as the client names it. ``client`` and
    the versions are labels for telemetry, and the client also says whose
    models the run prefers (``route.caller``); a hook is not told its client's
    version, and what it does not know it does not say.
    """
    if "\x00" in (found.text or ""):
        # The task is typed again, by a hook or by a person, as an argument of a
        # command. No command line carries this character.
        raise refusal(
            ErrorCode.INVALID_REQUEST,
            "the task holds a NUL character, which no command can carry; take it out",
        )
    cwd = workdir(cwd)
    if cwd is None:
        raise refusal(ErrorCode.INVALID_REQUEST, "the client named no working directory")
    document: dict[str, Any] = {
        "contract_version": "1",
        "mode": found.mode,
        "task": {"jira_key": found.jira_key, "text": found.text},
        "workspace": {"cwd": cwd},
        "idempotency_key": key,
        "client": {"name": client, "version": version, "bundle_version": bundle_version},
    }
    project = project_of(cwd)
    if project is not None:
        document["project"] = project
    if found.budget_usd is not None:
        document["budget"] = {"max_cost_usd": str(found.budget_usd)}
    try:
        return TaskRequest.parse(document)
    except ValidationError as error:
        raise invalid(error) from None


def typed(asked: TaskRequest) -> str:
    """A request as the command a person types for it, in the common convention.

    Read by the matcher it gives the same mode, task and budget, so submitting
    it with the request's key is the same request (``TaskRequest.fingerprint``).
    """
    budget = asked.budget.max_cost_usd if asked.budget is not None else None
    return typed_command(asked.mode.value == "plan", budget, asked.task.jira_key, asked.task.text)


def replay(asked: TaskRequest, installation: str | os.PathLike[str], router: str | None) -> str:
    """The command that asks for a request again, with its key: the same run, or the one start.

    It names the installation and, when one greeted, the router the request
    was sent to. A supervisor with another store at that place is then not
    asked: it would not know the key, and would start the task anew.
    """
    return replay_of(
        typed(asked),
        asked.idempotency_key,
        asked.workspace.cwd,
        installation,
        router,
        asked.client.name,
    )


#: Why a run of the hook that looked for its note and found nothing to go on sent nothing.
NOT_ASKED = "The hook failed or ran out of time before it had asked a router."


def _project(asked: TaskRequest) -> str:
    """The project of a request in the words of a message."""
    return f"project {asked.project}" if asked.project else "project chosen by the router"


def routed(answer: SubmitResponse, asked: TaskRequest, installation: str | os.PathLike[str]) -> str:
    """What the session is told about a prompt the router took."""
    again = "" if answer.created else " It is the run this prompt already started; no second one."
    return (
        f"[agent-router] The user's prompt was handed to the agent router as run "
        f"{answer.run_id} (mode {answer.mode.value}, {_project(asked)}).{again}\n"
        "The router carries the task out under its own policy, with its own agents. Do not "
        "do the task yourself, and do not read, change or run anything for it.\n"
        f"Tell the user the run id. Then follow the run with the agent-router tools: "
        f"task_status about every {answer.poll_after_s} s until the state is completed, "
        "blocked, failed or cancelled, then task_result. Its answer, when it has one, is the "
        "answer to the user's prompt: give it as it is. A delivery that was applied means the "
        "files it names are changed in the working tree, uncommitted, as if this session had "
        "changed them: say which. A conflicted one wrote nothing: say why, with the blockers "
        "and the patch file. A failed one may have left changes in the paths it names: give "
        "its explanation and those paths, then the blockers and the patch file. A patch without "
        "a delivery is not in the tree: give its file. Report its cost too. Use task_cancel "
        "only when the user asks for it.\n"
        "Without those tools, stop after the run id and give the user this command: "
        + command_line(installation, "status", answer.run_id)
    )


def handed_over(
    answer: SubmitResponse, asked: TaskRequest, installation: str | os.PathLike[str]
) -> str:
    """What the person is shown when the routed prompt is kept from the session."""
    again = "" if answer.created else " It is the run this prompt already started."
    return (
        f"agent-router: routed as run {answer.run_id} (mode {answer.mode.value}, "
        f"{_project(asked)}).{again}\n"
        "This session was not given the task. Follow the run by asking for it, or with: "
        + command_line(installation, "status", answer.run_id)
    )


def already(
    run: str, why: str, installation: str | os.PathLike[str], *, asked: bool | None = True
) -> str:
    """What the person is shown for a prompt that is a run already, when the router did not say so.

    An earlier run of the hook for the same prompt, or the command a person
    ran with its key, got the router's receipt. This run did not. ``asked``
    is what it did itself: a router answered its asking (true), it sent
    nothing (false), or it was at sending when it ended and no answer says
    which (``None``).
    """
    if asked:
        did = "It was asked for with the same key, which starts no second run"
    elif asked is None:
        did = (
            "It was asked for with the same key, or was just about to be, which starts no "
            "second run"
        )
    else:
        did = "This run of the hook sent nothing"
    return (
        f"agent-router: this prompt is run {run} already. An earlier asking for it got the "
        f"router's receipt.\n{why}\n"
        f"{did}, and the task was not started another way. Follow the run by asking for it, "
        "or with: " + command_line(installation, "status", run)
    )


def another(run: str | None, installation: str | os.PathLike[str]) -> str:
    """What the person is shown when the key of a prompt was used for another request.

    The key is made of the session, the prompt's id and its text. The request
    is also made of where it was asked from and of how the hook reads the
    text. So this is the same text asked again under the same id from another
    directory, or read by another version of the hook: rare, and never a
    request to send under the old key, where it would go to the router the
    old one went to.
    """
    became = (
        f"is run {run}. Follow that run with: " + command_line(installation, "status", run)
        if run is not None
        else "has no answer that this machine knows of."
    )
    return (
        "agent-router: nothing was sent. The key of this prompt was used before for a request "
        "that differs from this one: the same text, asked from another directory or read by "
        f"another version of the hook. That request went to the router of {installation} and "
        f"{became}\nThe task was not started another way. Typed again, the command is a new "
        "request with a key of its own."
    )


def unmatched(
    run: str | None, why: str, installation: str | os.PathLike[str], command: str | None
) -> str:
    """What the person is shown when the key was used before and this run cannot tell for what.

    A note is of one request, and what it says is said of a prompt only when
    the prompt's request is that one. This run made no request to hold
    against the note: the prompt cannot be one where it was asked, or the run
    was stopped before it had made it. So the note's request is named as the
    earlier use of the key, and not as this prompt.

    A run that the note names is followed as that request's. Without one,
    ``command`` asks with the key. That command makes the request itself and
    holds it against the note before it sends anything, so it is safe
    whichever request the prompt is.
    """
    told = (
        f"agent-router: nothing was sent by this run of the hook. {why}\n"
        "The key of this prompt was used before, for a request that went to the router of "
        f"{installation} and "
    )
    same = (
        "Whether this prompt is that request could not be told, so nothing that is known of "
        "that one is said of this prompt. The task was not started another way."
    )
    if run is not None:
        follow = command_line(installation, "status", run)
        return f"{told}is run {run}. Follow that run with: {follow}\n{same}"
    told += f"has no answer that this machine knows of.\n{same}\n{asking(command)}"
    if command is None:
        return told
    return (
        f"{told}\nThat command sends nothing, and says so, when this prompt is another "
        "request than that one."
    )


def blocked(error: RouterError, command: str | None = None) -> str:
    """What the person is shown when this run of the hook was refused and nothing else is open.

    A refusal is of one asking: no router was reached, or the router judged
    the attempt by what held when it arrived. Where that need not hold a
    moment later (the codes to retry: nobody listens yet, a router that is
    not ready), another run of the hook for the same prompt that waited for
    the note asks then, and can be given a run. So such a run speaks of
    itself and gives the key (``command``). It does not say that typing the
    task again is safe: typed again it is a second request, beside the one
    the other run may have got through.

    A refusal that a person has to do something about is the same for
    whoever asks this installation with this prompt while its policy stands,
    and is said of the prompt. A second hook entry that selects another
    installation asks another router under another policy, and can be
    answered otherwise: the message speaks for the one that was asked.
    """
    if not error.retryable:
        return (
            f"agent-router: not routed ({error.code.value}). {error.message}\n"
            "This prompt started no run, and the task was not started another way. Typing "
            "it again as it is will be refused again."
        )
    return (
        f"agent-router: not routed by this run of the hook ({error.code.value}). "
        f"{error.message}\n"
        "This run of the hook started nothing, and the task was not started another way. "
        "What stopped it need not last: whether another run of the hook for this same prompt "
        "asks after this one and is given a run is not known to this one.\n"
        f"{asking(command)}"
    )


class Handoff:
    """One prompt that asked for routing, on its way to the router.

    It knows how far it got. So whatever happens, its own deadline included,
    the person is told one of four true things (``outcome``): the run; a
    refusal that is the same for whoever asks this installation, and that
    this prompt then started no run; that this run of the hook started nothing, where another
    run for the prompt may; or that nobody here knows whether the router
    took it. In the last two the person is told how to ask without starting
    the task twice, and never to type it again.

    Once an attempt was sent and not settled, only a receipt for the request
    settles it. A refusal of a later attempt does not: the router judges an
    attempt by what holds when it arrives, before it looks for the key, so it
    can refuse the second asking of a request whose first asking it took.

    That holds from one run of the hook to the next. The request is noted
    before it is sent, and the note then says how it ended. A run for a prompt
    that an earlier run sent, or was about to send, starts from "not known"
    and with the router that run was greeted by; a run for a prompt that is a
    run already says so when the router does not. A run that could not look
    for a note says only what it did itself.

    What a note says is said of this prompt only once the prompt's request
    was held against it, to the end: the request is made in every run, also
    in one that could only read the note while another run held it, and a
    note of another request, or one this run did not get to compare with its
    own, is named as the earlier use of the key (``another``, ``unmatched``).

    A run can be stopped between any two steps. So what it says of an
    earlier request, its run and where that went, is read from one line of
    the note and from nothing this run copied out of it. And what it says of
    itself is what it did, kept as one value that is said at the one place
    from which a request can leave (``_noting``): before it, the run sent
    nothing; after it and without an answer, the request was sent or was
    just about to be; "asked" outright only when a router answered.
    """

    #: Below this much time no further attempt is started.
    _LAST_ATTEMPT = 0.5
    _PAUSE = 0.2
    #: The exchange is given this much less than the hook has, so that it ends
    #: by its own clock and not by the hook's.
    _MARGIN = 0.25

    def __init__(
        self, found: Activation, event: dict[str, Any], options: Options, tasks: Tasks | None
    ) -> None:
        self._found = found
        self._event = event
        self._options = options
        self._tasks = tasks
        #: The installation this run's environment selects, found once.
        self._selected = located(options.config_dir)
        #: Where the request goes: the selected installation, or the one an
        #: earlier run for the same prompt sent it to. Every attempt and every
        #: printed command names it.
        self._installation = self._selected
        #: The router the first attempt was greeted by, in this run or in an
        #: earlier one for the same prompt. No other one is asked afterwards.
        self._router: str | None = None
        self._key = key_for(options.client, event)
        self._note = Note(self._key)
        #: Why this run cannot speak for an earlier one, while it cannot.
        self._unnoted: str | None = (
            "The hook failed or ran out of time before it had looked for a note of this prompt."
        )
        self._asked: TaskRequest | None = None
        self._accepted: SubmitResponse | None = None
        self._refused: RouterError | None = None
        #: The refusal is that this run reached no router, not a router's answer.
        self._nobody = False
        #: Whether the request this run made is the one the note of its key is
        #: of. ``None``: the two were not held against each other to the end,
        #: and until they are, nothing the note says is said of this prompt.
        self._same: bool | None = None
        #: This run could not make the request of the prompt. The refusal is
        #: the hook's own: no router was asked, and none refused.
        self._unmade = False
        #: An earlier run left this request with a router that may have it.
        self._earlier = False
        #: What this run did with the request itself, as one value, so that
        #: no interruption finds it half said. First: an asking of this run
        #: is open, the router may have the request and nothing settled
        #: that. Second: this run put the request to a router at all.
        #: Both are said at one place (``_noting``): a router greeted, and
        #: whoever tells that sends the request next. Before it nothing of
        #: this run has left, wherever the run is stopped.
        self._mine: tuple[bool, bool] = (False, False)

    @property
    def unknown(self) -> bool:
        """The router may have this request, and has not said so."""
        return self._earlier or self._mine[0]

    def answer(self, left: Callable[[], float]) -> str:
        """Hand the prompt over within what ``left`` says is left, and say what came of it."""
        try:
            taken = self._begin(left)
            # The request is made whether or not the note could be taken: what
            # a note says is this prompt's only when it is of this request.
            try:
                asked = request(
                    self._found,
                    cwd=self._event.get("cwd"),
                    client=self._options.client,
                    key=self._key,
                    bundle_version=self._options.bundle_version,
                )
            except Refused:
                self._unmade = True
                raise
            self._asked = asked
            # ``False``: the key was used for a request that is not this one.
            # Sent under it, this one would go where that one went. The
            # answer is kept only when the comparison came to its end.
            same = self._note.of in (None, asked.fingerprint())
            self._same = same
            if same and taken:
                self._submit(asked, left)
        except Unanswered:
            pass
        except Refused as refused:
            self._refused = refused.error
            self._nobody = isinstance(refused, Unsent)
        finally:
            self._end()
        return self.outcome()

    def _begin(self, left: Callable[[], float]) -> bool:
        """Take the note of this request. ``False``: this run sends nothing."""
        try:
            self._earlier = self._note.take(left, self._LAST_ATTEMPT)
        except Busy:
            self._unnoted = (
                "Another run for this same prompt, the hook's or the command with its key, "
                "was handing it over and had not "
                "finished in time. Its answer is the one to go by."
            )
            # What that run has written so far is read. It is not waited for.
            self._note.peek()
            self._earlier = self._note.earlier
            self._adopt()
            return False
        except Unreadable as error:
            self._unnoted = (
                "The hook's note of this prompt cannot be read as one "
                f"({error.strerror}: {self._note.path}). Where the prompt went before is "
                "not known, and the hook sends nothing to a router it would have to guess."
            )
            return False
        except OSError as error:
            self._unnoted = (
                "The hook could not look for its note of this prompt "
                f"({error.strerror or 'error'}), and it sends nothing it has not noted."
            )
            return False
        # Where the note says the request went is taken up before this run
        # counts as one that has looked: stopped before, it speaks for nobody.
        self._adopt()
        self._unnoted = None
        return True

    def _adopt(self) -> None:
        """Go on where the note says the request went, whatever is selected now."""
        if self._note.installation is not None:
            self._installation = self._note.installation
        self._router = self._note.router

    def _end(self) -> None:
        """Leave the note saying how far the request got, for the next run of the hook."""
        if not self._note.taken:
            return
        if self._unnoted is not None:
            # Stopped before the note was read: what it says is not this run's to change.
            self._note.close()
            return
        # Where a request goes was written when a router greeted, and nowhere
        # else: a run that sent nothing has nothing to add to the note.
        with contextlib.suppress(OSError):
            if self._accepted is not None and self._asked is not None:
                self._note.settle(
                    self._installation,
                    self._accepted.run_id,
                    self._router,
                    self._asked.fingerprint(),
                )
            elif not self.unknown:
                # Nothing was sent, or the router refused the one asking there
                # was. A note an earlier run wrote in stays (``Note.drop``).
                self._note.drop()
        self._note.close()

    def _noting(self, router: str | None) -> None:
        """A router greeted and nothing is sent yet: the note says where the request goes.

        Raises ``OSError``, and then nothing is sent. What is written here is
        what a later run of the hook has when this one is stopped at any point
        after it: the installation and the one router that may have the
        request.
        """
        assert self._asked is not None
        self._router = router or self._router
        # From here the router may have the request, whatever interrupts this:
        # whoever told of the greeting sends it next. Said before the note is
        # written, so that the note never holds a line of this run while the
        # run says that it sent nothing.
        self._mine = (True, True)
        self._note.write(self._installation, self._router, self._asked.fingerprint())

    def _submit(self, asked: TaskRequest, left: Callable[[], float]) -> None:
        """Ask until the router settles the request or the time is up.

        The key makes asking again safe, and it is the same router that is
        asked again: the one that greeted the first attempt.
        """
        while True:
            mine = self._mine
            tasks = self._tasks or supervisor(
                self._installation,
                timeout=max(left() - self._MARGIN, 0),
                router=self._router,
                greeted=self._noting,
            )
            try:
                if self._tasks is not None:
                    # A router that was handed in greets nobody. It is noted here.
                    try:
                        self._noting(getattr(tasks, "router", None))
                    except OSError as error:
                        raise refusal(
                            ErrorCode.ROUTER_UNAVAILABLE,
                            "the request could not be noted before it was sent "
                            f"({error.strerror or 'error'}); nothing was sent to a router",
                            kind=Unsent,
                        ) from None
                # The receipt settles the request, whoever asked for it first.
                self._accepted = tasks.submit(asked)
                return
            except Unanswered:
                pass
            except Unsent:
                # This attempt reached nobody. It says nothing about an earlier one.
                self._mine = mine
                if not mine[0]:
                    # Nor did an earlier attempt of this run reach anybody:
                    # there is no answer to wait for.
                    raise
            except Refused:
                # The router's answer to this attempt: it was asked, and it
                # started nothing now. What an earlier, unanswered attempt
                # did is as unknown as before.
                self._mine = (mine[0], True)
                raise
            finally:
                self._router = getattr(tasks, "router", None) or self._router
            if left() < self._LAST_ATTEMPT:
                raise refusal(ErrorCode.ROUTER_UNAVAILABLE, "no answer in time", kind=Unanswered)
            time.sleep(self._PAUSE)

    def _again(self, said: Said | None = None) -> str | None:
        """The command that asks for this request again, when one can be given.

        With ``said``, a line of the note, it goes where that line says the
        request of the key went, whatever this run took up of the note.
        """
        installation = said.installation if said is not None else self._installation
        router = said.router if said is not None else self._router
        if self._asked is not None:
            return replay(self._asked, installation, router)
        # The request itself was not made in this run. What an earlier run sent
        # was made of the same event, and so is the command.
        return for_event(
            self._found,
            self._event,
            self._options.client,
            None,
            key=self._key,
            installation=installation,
            router=router,
        )

    def _not_known(self) -> str:
        sent, put = self._mine
        if sent:
            # Said so that it holds wherever the run was stopped: also
            # between the router's greeting and the first byte to it.
            how = "It was sent, or was just about to be, and no answer that settles it came back."
        elif self._unnoted is not None:
            how = self._unnoted
        else:
            how = (
                "An earlier run of the hook for this same prompt sent it, or was about to, "
                "and did not learn what became of it."
            )
        later = ""
        if self._refused is None and not put and self._unnoted is None:
            later = "This run of the hook failed or ran out of time before it had asked a router.\n"
        if self._refused is not None:
            said = f"({self._refused.code.value}): {self._refused.message}"
            if self._nobody:
                later = f"This run reached no router {said}\n"
            elif self._unmade:
                later = (
                    f"This run could not make the request of the prompt {said}\nThat is "
                    "about this run. It does not say what became of the earlier one.\n"
                )
            elif sent:
                later = (
                    f"Asked again, the router refused {said}\nThat is about the second "
                    "asking. It does not say what became of the first.\n"
                )
            else:
                later = (
                    f"This run was refused {said}\nThat is about this asking. It does not "
                    "say what became of the earlier one.\n"
                )
        return (
            f"agent-router: it is not known whether the router took this task. {how}\n"
            f"{later}{asking(self._again())}\nThe task was not started another way."
        )

    def outcome(self) -> str:
        """The hook's answer for the prompt as things stand. It never lets the prompt through."""
        if self._accepted is not None and self._asked is not None:
            if self._installation != self._selected:
                # The session's own tools ask the installation it selects.
                return stop(
                    handed_over(self._accepted, self._asked, self._installation)
                    + f"\nIt went to the router of {self._installation}, where an earlier run "
                    "of the hook for this prompt had sent it. The installation selected now is "
                    f"{self._selected}."
                )
            if self._options.routed == "stop":
                return stop(handed_over(self._accepted, self._asked, self._installation))
            return tell(routed(self._accepted, self._asked, self._installation))
        # One line of the note, taken once: the run it names and where that
        # run is are said together or not at all.
        said = self._note.says
        if said is not None and self._same is False:
            return stop(another(said.run, said.installation))
        if said is not None and self._same is None:
            # The note is of a request, and this run held none against it to the end.
            if self._unmade and self._refused is not None:
                why = (
                    "The request of this prompt could not be made "
                    f"({self._refused.code.value}): {self._refused.message}"
                )
            elif self._asked is None:
                why = "The hook failed or ran out of time before it had made the request."
            else:
                why = (
                    "The hook failed or ran out of time before it had held the request of "
                    "this prompt against that one."
                )
            return stop(unmatched(said.run, why, said.installation, self._again(said)))
        if said is not None and said.run is not None:
            _, put = self._mine
            # A router answered this run, it sent nothing, or it ended at sending.
            asked: bool | None = None if put else False
            if self._unnoted is not None:
                why = self._unnoted
            elif self._refused is not None:
                refused = f"({self._refused.code.value}): {self._refused.message}"
                if put:
                    why, asked = f"Asked again now, the router refused {refused}", True
                else:
                    why = f"This run of the hook reached no router {refused}"
            elif put:
                why = "This run of the hook got no answer from the router in time."
            else:
                why = "This run of the hook failed or ran out of time before it had asked a router."
            return stop(already(said.run, why, said.installation, asked=asked))
        if self.unknown:
            return stop(self._not_known())
        if self._unnoted is not None:
            return stop(sent_nothing(self._unnoted, self._again()))
        if self._refused is not None:
            retry = self._refused.retryable
            return stop(blocked(self._refused, self._again() if retry else None))
        # This run sent nothing, and that is all it knows: it held the note
        # of the prompt, and another run for the same prompt that waited for
        # the note sends as soon as it has it. So the person is not sent
        # back to the keyboard, where the task would be a second request.
        # They are given the key, under which the task is started once
        # whoever asks for it and however often.
        return stop(sent_nothing(NOT_ASKED, self._again()))
