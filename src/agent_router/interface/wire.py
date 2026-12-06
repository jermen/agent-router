"""The task interface over the supervisor's Unix socket.

One principal has one supervisor (ADR 0001). Whatever a client starts is a
front end: the stdio MCP server, the command line and the activation hook each
ask the supervisor through the socket of its installation, so two sessions, a
reconnect and a restarted client reach the same runs, and closing a session
ends none.

An installation is named by its configuration directory everywhere, and a
front end finds the socket from that name and the user's home directory alone
(``socket_of``): it reads no document and needs nothing of the installation to
be writable. So nothing an operator saves there, a registry the router refuses
or a state directory it will not move to, comes between a person and the runs
a supervisor still serves. And a configuration that root keeps for the user
(ADR 0009) has a socket like any other.

The protocol is as small as the interface. The supervisor speaks first:

    greeting  {"v": 2, "router": "<identity>"}\n
    request   {"v": 2, "op": "task_status", "arguments": {...}}\n
    answer    {"v": 2, "outcome": "done",    "result": {...}}\n
              {"v": 2, "outcome": "refused", "error": {...RouterError...}}\n
              {"v": 2, "outcome": "unknown", "error": {...RouterError...}}\n

One request and one answer per connection, each one line of JSON. The
arguments and the result are the contracts of the operation
(``interface.OPERATIONS``) and are validated on both sides. A request names no
caller: the supervisor serves one principal and accepts only connections of
its own user, which it reads from the socket and not from the request.

The greeting names the router: the store of runs behind the socket
(``identity``). A front end reads it before it sends anything. It can then
refuse to ask a router other than the one a request was first sent to, and a
command that asks for a request again names the router it means. Another
store at the same place, a state directory that was emptied or exchanged, is
another router, and a key that is not known there would start the task again.

``refused`` is the router's statement about this request: it did not carry it
out. ``unknown`` is the answer when the router failed while it served the
request. The supervisor itself cannot say then what became of it, and says
that instead of an error a caller would read as "nothing happened".

``SocketTasks`` is the front end's side. ``answer`` and ``Listener`` are the
supervisor's side as far as this protocol goes; its lock, its start and its
idle exit are TCD-69's.

A front end that cannot reach a supervisor answers ``router_unavailable``. It
never does anything else instead. It also says which of two things happened:
nothing was sent (``Unsent``), or the request was on its way and no answer
that settles it came back (``Unanswered``), in which case nobody on this side
knows whether the router took it. Every operation is idempotent, so asking the
same router again with the same arguments is how one finds out.

The peer check needs a system that names the user at the other end of a socket
(``SO_PEERCRED``, Linux). Elsewhere no listener starts and no front end asks.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import secrets
import socket
import stat
import struct
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ..basics import RUN_DIRECTORY, home_of, installed_directory
from ..contracts.api import (
    CancelResponse,
    ErrorCode,
    RouterError,
    RunStatus,
    SubmitResponse,
)
from ..contracts.base import Contract
from ..contracts.result import TaskResult
from ..contracts.task import TaskRequest
from . import OPERATIONS, Refused, Tasks, Unanswered, Unsent, call, invalid, refusal

#: The supervisor's socket, in the directory of its installation there.
SOCKET_FILE = "supervisor.sock"
#: The name of the store of runs, inside the state directory it is the name of.
IDENTITY_FILE = "router-id"
PROTOCOL = 2
#: ``0`` keeps every front end from starting a supervisor where none answers.
START_ENV = "AGENT_ROUTER_START"
#: A greeting is a version and a name.
MAX_GREETING = 1024
_IDENTITY = re.compile(r"[0-9a-f]{32}")
#: A request is a task's text and a few identifiers. Nothing longer is read.
MAX_REQUEST = 1 << 20
#: A result names every dispatch, artifact and finding of a run, never their content.
MAX_ANSWER = 16 << 20
#: How long a listener that is closed waits for its own thread to end. The
#: thread ends as soon as it runs: the wait is for a machine that is busy.
LINGER_S = 5.0


def _line(document: dict[str, Any]) -> bytes:
    return json.dumps(document, separators=(",", ":"), ensure_ascii=False).encode() + b"\n"


def _refused(error: RouterError) -> bytes:
    return _line({"v": PROTOCOL, "outcome": "refused", "error": error.model_dump(mode="json")})


def _unknown(error: RouterError) -> bytes:
    return _line({"v": PROTOCOL, "outcome": "unknown", "error": error.model_dump(mode="json")})


def greeting(router: str) -> bytes:
    """What a supervisor says first on every connection: its protocol and which router it is."""
    return _line({"v": PROTOCOL, "router": router})


def answer(tasks: Tasks, request: bytes) -> bytes:
    """The supervisor's answer to one request line. It always is one: an error is an answer.

    A request that was not understood, and one the router refused, were not
    carried out, and the answer says so. A failure while the request was
    served is another thing: the operation had begun, and what it had done by
    then is not known here. That is answered as unknown, never as an error a
    caller could read as "nothing was started".
    """
    try:
        document = json.loads(request)
    except (ValueError, RecursionError):
        return _refused(refusal(ErrorCode.INVALID_REQUEST, "the request is not JSON").error)
    if not isinstance(document, dict) or document.get("v") != PROTOCOL:
        return _refused(
            refusal(ErrorCode.INVALID_REQUEST, f"this router speaks protocol {PROTOCOL}").error
        )
    if set(document) != {"v", "op", "arguments"}:
        return _refused(
            refusal(ErrorCode.INVALID_REQUEST, "a request is v, op and arguments").error
        )
    try:
        result = call(tasks, document["op"], document["arguments"])
        # Putting the answer into words is part of serving the request: by
        # now the operation was carried out, and a failure here is not "no".
        return _line({"v": PROTOCOL, "outcome": "done", "result": result.model_dump(mode="json")})
    except Refused as refused:
        if isinstance(refused, Unanswered) or refused.error.code is ErrorCode.INTERNAL:
            # Not a decision about the request: something broke on the way.
            return _unknown(refused.error)
        return _refused(refused.error)
    except Exception:
        # Whatever went wrong inside is the router's to log. The caller learns
        # that the request was not answered, and nothing about how.
        return _unknown(
            refusal(
                ErrorCode.INTERNAL,
                "the router failed while it served the request; what became of the request "
                "is not known",
            ).error
        )


def identity(state_dir: Path) -> str:
    """The name of the router whose runs a state directory keeps. Made once, then read.

    It is kept with the runs, so it goes where they go and ends when they do:
    a state directory that was emptied gets a new one. What the name does not
    say is that the directory still holds every run it ever answered for: a
    copy of it, and a copy put back from a backup, has the name and may lack
    the runs that came later (ADR 0011, "Which router answers").

    The file appears whole or not at all: the name is written beside it and
    given its final name in one step that fails when another process was
    first. A start that was interrupted leaves no file a later start would
    trip over. Raises ``OSError`` when it cannot be read or made, and
    ``ValueError`` when the file holds something else.
    """
    path = state_dir / IDENTITY_FILE
    for _ in range(2):
        try:
            handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            made, name = _publish(path)
            if made:
                return name
            continue
        with os.fdopen(handle, "rb") as kept:
            name = kept.read(64).decode("ascii", "replace").strip()
        if not _IDENTITY.fullmatch(name):
            raise ValueError(f"{path} does not hold a router's name")
        return name
    raise OSError(errno.EAGAIN, f"{path} could not be read or made")


def _publish(path: Path) -> tuple[bool, str]:
    """Make the file of a router's name, whole. ``False``: another process made it first."""
    import tempfile

    name = secrets.token_hex(16)
    handle, written = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="ascii") as file:
            file.write(name + "\n")
            file.flush()
            os.fsync(file.fileno())
        try:
            # A link is made or it is not, and it is not made over a file that is there.
            os.link(written, path)
        except FileExistsError:
            return False, name
        return True, name
    finally:
        with contextlib.suppress(OSError):
            os.unlink(written)


@contextlib.contextmanager
def _address(path: Path) -> Iterator[str]:
    """An address the system takes for a socket at a path, however long the path is.

    A Unix socket's address holds about a hundred bytes, and a state directory
    can lie deeper than that. Where the system offers it, the socket is then
    named through a descriptor of its directory.
    """
    plain = str(path)
    if len(os.fsencode(plain)) < 100 or not os.path.isdir("/proc/self/fd"):
        yield plain
        return
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        yield f"/proc/self/fd/{directory}/{path.name}"
    finally:
        os.close(directory)


def peer_uid(connection: socket.socket) -> int | None:
    """The user at the other end of a Unix socket. ``None`` where the system cannot tell.

    Both ends treat ``None`` as somebody else. The socket's promise is that
    only its own user is answered, and a system that does not say who is there
    cannot keep it: on such a system no listener starts and no front end asks.
    """
    option = getattr(socket, "SO_PEERCRED", None)
    if option is None:
        return None
    packed = connection.getsockopt(socket.SOL_SOCKET, option, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", packed)
    return int(uid)


#: What a front end says where the system does not name the peer of a socket.
NO_PEER = "this system does not say who is at the other end of a socket (the router needs Linux)"


def _left(until: float) -> float:
    """What is left of a deadline, as a socket timeout. Raises ``TimeoutError`` when none is."""
    left = until - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def _send(connection: socket.socket, data: bytes, until: float) -> None:
    """All of ``data``, by a deadline for the whole of it. Raises ``OSError``."""
    view = memoryview(data)
    while view:
        connection.settimeout(_left(until))
        view = view[connection.send(view) :]


def greets(path: Path, until: float) -> bool:
    """Whether a supervisor listens at a socket and greets in this program's protocol.

    Nothing is asked: the connection is closed after the greeting. A socket
    an ended supervisor left is there and does not answer.
    """
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        connection.settimeout(_left(until))
        with _address(path) as address:
            connection.connect(address)
        line = _read_line(connection, MAX_GREETING, until)
        document = json.loads(line) if line is not None else None
    except (OSError, ValueError, RecursionError):
        return False
    finally:
        connection.close()
    return isinstance(document, dict) and document.get("v") == PROTOCOL


def _read_line(connection: socket.socket, limit: int, until: float) -> bytes | None:
    """One line, without its end, by a deadline for the whole of it.

    ``None`` when it is longer than the limit or the other end closed before
    the line ended. Raises ``OSError`` when the time is up first.
    """
    received = bytearray()
    while len(received) <= limit:
        connection.settimeout(_left(until))
        chunk = connection.recv(65536)
        if not chunk:
            return None
        end = chunk.find(b"\n")
        if end >= 0:
            received += chunk[:end]
            return bytes(received) if len(received) <= limit else None
        received += chunk
    return None


class _Absent(Unsent):
    """Nothing listens: no socket, or nobody accepts on it. A supervisor may be started."""


class SocketTasks:
    """The four operations, asked of the supervisor behind a socket.

    ``timeout`` is for one operation as a whole: connecting, the greeting,
    sending and reading the answer together take no longer.

    ``router`` is the router this object asks. Given, no other one is asked:
    a supervisor that greets with another name gets no request. Not given, it
    is the first one that greets, and stays that one.

    Every failure to get an answer that settles the request is a ``Refused``,
    of one of three kinds that a caller can tell apart:

    * ``Unsent``: nothing left this process. The socket is not there, is not
      this user's, nobody accepted the connection, or the supervisor there is
      not the router that was meant. No router acted.
    * ``Unanswered``: the request was on its way and no answer that settles it
      came back, or the router itself answered that it failed while serving
      it. Whether it was carried out is not known here. Asking the same router
      again with the same arguments finds out, and starts nothing twice.
    * any other ``Refused``: the router's own answer, and it did not carry the
      request out.

    None of them is retried here and none is worked around.
    """

    def __init__(
        self,
        path: Path,
        *,
        timeout: float = 30.0,
        router: str | None = None,
        installation: Path | None = None,
        greeted: Callable[[str], None] | None = None,
        start: Callable[[], bool] | None = None,
    ) -> None:
        self._path = path
        #: Starts a supervisor where none is there, once (``supervise.started``): whether
        #: one listens now. Only when no socket is there or nobody accepts on it.
        self._start = start
        #: Told the router's name once it greeted and before a submission's
        #: first byte is sent. An ``OSError`` from it stops the submission.
        self._told = greeted
        #: What the socket is the socket of, for a person to read.
        self._of = installation if installation is not None else path.parent
        self._timeout = timeout
        #: The router that is asked: the one that was named, or the one that greeted.
        self.router = router

    def _unsent(self, why: str) -> Unsent:
        return refusal(
            ErrorCode.ROUTER_UNAVAILABLE, f"{why}; nothing was sent to a router", kind=Unsent
        )

    def _connect(self, until: float) -> socket.socket:
        """A connection to this user's socket, greeted by the router that is meant.

        Where nobody is there and this object may start a supervisor, it does,
        and asks the one it started.
        """
        try:
            return self._connected(until)
        except _Absent as absent:
            start, self._start = self._start, None
            if start is None or not start():
                # Callers are told that nothing was sent, as by any other front end.
                raise Unsent(absent.error) from None
        try:
            return self._connected(until)
        except _Absent as absent:
            raise Unsent(absent.error) from None

    def _connected(self, until: float) -> socket.socket:
        try:
            found = os.lstat(self._path)
            directory = os.stat(self._path.parent)
        except OSError:
            raise _Absent(self._unsent(f"no router is running for {self._of}").error) from None
        mine = os.geteuid()
        if not stat.S_ISSOCK(found.st_mode) or found.st_uid != mine:
            raise self._unsent("the router's socket is not a socket of this user")
        if directory.st_uid != mine or directory.st_mode & 0o022:
            raise self._unsent(
                f"{self._path.parent}, where the router's socket is, can be written by "
                "somebody else"
            )
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            try:
                connection.settimeout(_left(until))
                with _address(self._path) as address:
                    connection.connect(address)
                peer = peer_uid(connection)
            except OSError:
                raise _Absent(self._unsent("no router answers on its socket").error) from None
            if peer != mine:
                raise self._unsent(
                    NO_PEER if peer is None else "the router's socket is served by another user"
                )
            try:
                line = _read_line(connection, MAX_GREETING, until)
            except OSError:
                raise self._unsent("no router greeted on its socket in time") from None
            self._greeted(line)
        except BaseException:
            connection.close()
            raise
        return connection

    def _greeted(self, line: bytes | None) -> None:
        """Take the supervisor's first line, or refuse to ask it anything."""
        try:
            document = json.loads(line) if line is not None else None
        except (ValueError, RecursionError):
            document = None
        name = document.get("router") if isinstance(document, dict) else None
        if (
            not isinstance(document, dict)
            or set(document) != {"v", "router"}
            or document["v"] != PROTOCOL
            or not isinstance(name, str)
            or not _IDENTITY.fullmatch(name)
        ):
            raise self._unsent(
                f"what serves the router's socket does not speak protocol {PROTOCOL} of this "
                "program (another version of the router?)"
            )
        if self.router is not None and name != self.router:
            raise self._unsent(
                f"the router of {self._of} is {name}, and the request is for router "
                f"{self.router}: it keeps other runs, and a request it does not know would "
                "start there anew"
            )
        self.router = name

    def _ask(self, name: str, arguments: Contract) -> Contract:
        request = _line({"v": PROTOCOL, "op": name, "arguments": arguments.model_dump(mode="json")})
        if len(request) > MAX_REQUEST:
            raise refusal(ErrorCode.INVALID_REQUEST, "the request is too large", kind=Unsent)
        until = time.monotonic() + self._timeout
        connection = self._connect(until)
        if name == "task_submit" and self._told is not None and self.router is not None:
            # Whoever keeps a note of the request has it written, with the
            # router's name, before the router can have the request.
            try:
                self._told(self.router)
            except OSError as failed:
                connection.close()
                raise self._unsent(
                    "the request could not be noted before it was sent "
                    f"({failed.strerror or 'error'})"
                ) from None
            except BaseException:
                connection.close()
                raise
        # From the first byte on, the router may have the request.
        unknown = "; whether it carried the request out is not known. Ask the same router "
        unknown += "again with the same arguments (a submission: the same idempotency key) "
        unknown += "to find out"
        try:
            _send(connection, request, until)
            line = _read_line(connection, MAX_ANSWER, until)
        except OSError:
            raise refusal(
                ErrorCode.ROUTER_UNAVAILABLE,
                "the router did not answer in time" + unknown,
                kind=Unanswered,
            ) from None
        finally:
            connection.close()
        problem = refusal(
            ErrorCode.INTERNAL,
            "the router's answer is not one of its contracts" + unknown,
            kind=Unanswered,
        )
        try:
            document = json.loads(line) if line is not None else None
        except (ValueError, RecursionError):
            raise problem from None
        if not isinstance(document, dict) or document.get("v") != PROTOCOL:
            raise problem
        outcome = document.get("outcome")
        try:
            if outcome == "done" and set(document) == {"v", "outcome", "result"}:
                answers = OPERATIONS[name].answers
                # A result is one the router's ledger kept: read by the rules it was decided
                # under, as the ledger reads it (``TaskResult.recorded``, ADR 0022).
                read = TaskResult.recorded if answers is TaskResult else answers.parse
                return read(document["result"])
            if outcome in ("refused", "unknown") and set(document) == {"v", "outcome", "error"}:
                error = RouterError.parse(document["error"])
                if outcome == "refused" and error.code is not ErrorCode.INTERNAL:
                    raise Refused(error)
                # The router says itself that it does not know what it did.
                raise refusal(
                    ErrorCode.INTERNAL,
                    "the router failed while it served the request" + unknown,
                    run_id=error.run_id,
                    kind=Unanswered,
                )
        except ValidationError:
            raise problem from None
        raise problem

    def submit(self, request: TaskRequest) -> SubmitResponse:
        answered = self._ask("task_submit", request)
        assert isinstance(answered, SubmitResponse)
        return answered

    def status(self, run_id: str) -> RunStatus:
        answered = self._ask("task_status", _reference("task_status", run_id=run_id))
        assert isinstance(answered, RunStatus)
        return answered

    def result(self, run_id: str) -> TaskResult:
        answered = self._ask("task_result", _reference("task_result", run_id=run_id))
        assert isinstance(answered, TaskResult)
        return answered

    def cancel(self, run_id: str, reason: str | None = None) -> CancelResponse:
        answered = self._ask("task_cancel", _reference("task_cancel", run_id=run_id, reason=reason))
        assert isinstance(answered, CancelResponse)
        return answered


def _reference(name: str, **fields: Any) -> Contract:
    """The arguments of an operation from plain values, or the refusal a bad one gets."""
    try:
        return OPERATIONS[name].takes.parse(
            {key: value for key, value in fields.items() if value is not None}
        )
    except ValidationError as error:
        raise invalid(error) from None


class Listener:
    """The supervisor's end of the socket: a greeting, one request and one answer per connection.

    It binds a socket only its user can connect to, in a directory that is
    there already, and refuses a path that is taken: whether an old socket is
    stale is known to the holder of the installation's lock and to nobody else
    (TCD-69). A connection whose peer is another user, or cannot be named, is
    closed without a word, and on a system that names no peer the listener
    does not start.

    ``router`` is the name of the store of runs ``tasks`` answers from
    (``identity``). Every connection is told it before it may ask.
    """

    def __init__(self, path: Path, tasks: Tasks, *, router: str, timeout: float = 30.0) -> None:
        if getattr(socket, "SO_PEERCRED", None) is None:
            raise OSError(errno.ENOTSUP, NO_PEER)
        if not _IDENTITY.fullmatch(router):
            raise ValueError("a router's name is 32 hexadecimal characters (wire.identity)")
        self._path = path
        self._tasks = tasks
        self._router = router
        self._timeout = timeout
        self._closed = threading.Event()
        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        before = os.umask(0o177)
        try:
            with _address(path) as address:
                self._socket.bind(address)
        except OSError:
            self._socket.close()
            raise
        finally:
            os.umask(before)
        self._socket.listen(16)
        self._thread = threading.Thread(target=self._accept, name="task-socket", daemon=True)
        self._thread.start()

    def _accept(self) -> None:
        while not self._closed.is_set():
            try:
                connection, _ = self._socket.accept()
            except OSError:
                return
            if self._closed.is_set():
                connection.close()
                return
            threading.Thread(target=self._serve, args=(connection,), daemon=True).start()

    def _serve(self, connection: socket.socket) -> None:
        with contextlib.closing(connection), contextlib.suppress(OSError):
            if peer_uid(connection) != os.geteuid():
                return
            _send(connection, greeting(self._router), time.monotonic() + self._timeout)
            request = _read_line(connection, MAX_REQUEST, time.monotonic() + self._timeout)
            if request is None:
                error = refusal(ErrorCode.INVALID_REQUEST, "a request is one line of JSON").error
                _send(connection, _refused(error), time.monotonic() + self._timeout)
                return
            answered = answer(self._tasks, request)
            _send(connection, answered, time.monotonic() + self._timeout)

    def close(self) -> None:
        """Stop answering and take the socket away.

        The socket is shut down, which ends the wait for a connection, and
        closed only when the thread that waited has ended. Closed while that
        thread is on its way into the wait, the descriptor's number could be
        another socket's by the time it gets there, another listener's in
        the same process for one, and it would take that one's connections.

        Raises ``OSError`` when the thread has not ended in ``LINGER_S``. The
        socket is then still open and still at its place, so its number is
        nobody else's, and ``close`` can be called again.
        """
        self._closed.set()
        with contextlib.suppress(OSError):
            self._socket.shutdown(socket.SHUT_RDWR)
        self._thread.join(timeout=LINGER_S)
        if self._thread.is_alive():
            raise OSError(
                errno.EBUSY,
                "the listener's thread has not ended, so its socket is kept open",
                os.fspath(self._path),
            )
        self._socket.close()
        with contextlib.suppress(OSError):
            os.unlink(self._path)

    def __enter__(self) -> Listener:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def directory(config_dir: str | os.PathLike[str] | None = None) -> Path:
    """The installation that is meant, as an absolute path: the name every command prints."""
    return Path(os.path.abspath(installed_directory(config_dir)))


def socket_of(
    config_dir: str | os.PathLike[str] | None = None, *, home: str | os.PathLike[str] | None = None
) -> Path:
    """Where the supervisor of an installation listens. Nothing is read or made.

    A directory of the user's own, named after the installation's name. It
    depends on two things, the installation's absolute path and the user's
    home directory, and both are the same for the supervisor and for every
    front end of that user, whichever client started them.

    The path is the installation's name as it is said, with no link in it
    resolved: a directory that configuration management switches by a link
    keeps its supervisor. An installation reached under two names has two
    places, and whoever holds its lock (TCD-69) is the one supervisor.

    ``home`` is the ``HOME`` of the process that is meant, when that is not
    this one: a program a client starts with another one looks below that one
    (``client status``). It is read as that process reads it: an empty one is
    the root directory.
    """
    name = hashlib.sha256(os.fsencode(directory(config_dir))).hexdigest()[:32]
    below = home_of(None if home is None else {"HOME": os.fspath(home)})
    return Path(below) / RUN_DIRECTORY / name / SOCKET_FILE


def make_room(config_dir: str | os.PathLike[str] | None = None) -> Path:
    """The supervisor's side of ``socket_of``: the directory, made for this user alone.

    Returns the socket's path. Raises ``OSError`` when the directory cannot be
    made or is not this user's alone: a front end would not ask there.
    """
    path = socket_of(config_dir)
    own_directory(path.parent)
    return path


def own_directory(path: Path) -> None:
    """Make a directory for this user alone, or find that it is one. Raises ``OSError``."""
    before = os.umask(0o077)
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
    finally:
        os.umask(before)
    found = os.lstat(path)
    if (
        not stat.S_ISDIR(found.st_mode)
        or found.st_uid != os.geteuid()
        or stat.S_IMODE(found.st_mode) & 0o077
    ):
        raise OSError(errno.EPERM, f"{path} is not a directory of this user alone")


def supervisor(
    config_dir: str | os.PathLike[str] | None,
    *,
    timeout: float = 30.0,
    router: str | None = None,
    greeted: Callable[[str], None] | None = None,
    start: bool | None = None,
) -> SocketTasks:
    """The supervisor of an installation, by the socket that is named after it.

    Nothing of the configuration is read. The installation's directory is its
    name, and the socket's place follows from the name, so the supervisor is
    found the same way while it runs, whatever an operator has saved there
    since: a document the router refuses, or a state directory it will not
    move to, does not hide the runs it still serves. An operator who really
    moves the state stops the supervisor and starts one there; it listens at
    the same place and greets with the name of the store it then has.

    ``router`` names the router a request is meant for. Another one at this
    place is not asked. ``greeted`` is told the router's name before a
    submission is sent to it (``SocketTasks``). ``start``: where no
    supervisor is there, one is started and asked (``supervise.started``);
    by default unless ``AGENT_ROUTER_START`` is ``0``.
    """
    installation = directory(config_dir)
    if start is None:
        start = os.environ.get(START_ENV, "1") != "0"

    def started() -> bool:
        from ..ledger.supervise import started as starting

        return starting(installation)

    return SocketTasks(
        socket_of(installation),
        timeout=timeout,
        router=router,
        installation=installation,
        greeted=greeted,
        start=started if start else None,
    )
