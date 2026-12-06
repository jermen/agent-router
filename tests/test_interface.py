"""The task interface: four operations, the same by name, over a ledger and over the socket."""

from __future__ import annotations

import contextlib
import dataclasses
import errno
import json
import os
import socket
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import ROOT
from pydantic import ValidationError
from test_config import NOW, Installation, _install

from agent_router.config import BINDINGS_FILE, REGISTRY_FILE, TRUSTED_POLICY_FILE
from agent_router.config.repository import toplevel
from agent_router.contracts import Principal, TaskRequest, TaskResult
from agent_router.contracts.api import (
    CancelResponse,
    ErrorCode,
    RouterError,
    RunState,
    RunStatus,
    SubmitResponse,
)
from agent_router.contracts.lifecycle import Caller, ReferenceStore
from agent_router.interface import (
    OPERATIONS,
    LedgerTasks,
    Refused,
    Tasks,
    Unanswered,
    Unsent,
    call,
    wire,
)
from agent_router.interface.wire import Listener, SocketTasks, supervisor


@dataclass
class Served:
    """One installation whose runs are kept by a reference ledger, as a supervisor would."""

    installation: Installation
    request: TaskRequest
    tasks: LedgerTasks
    ledgers: ReferenceStore

    #: The name the supervisor of this installation greets with.
    router: str = "0" * 31 + "1"

    @property
    def socket(self) -> Path:
        """Where the supervisor of this installation listens, with the directory made for it."""
        return wire.make_room(self.installation.directory)

    def as_caller(self, principal: Principal) -> LedgerTasks:
        return LedgerTasks(self.tasks._ledger, Caller(principal), lambda: NOW)


def serve(base: Path) -> Served:
    installation = _install(base, "gateway.yaml", "alice")
    installation.state.mkdir(mode=0o700, exist_ok=True)
    installation.state.chmod(0o700)
    request = installation.request()
    run = installation.configuration().pin(installation.principal, request)
    ledgers = ReferenceStore(run.authority(), run.versions, toplevel, timedelta(days=7))
    tasks = LedgerTasks(ledgers.open(), Caller(installation.principal), lambda: NOW)
    return Served(installation, request, tasks, ledgers)


def another_store(served: Served) -> Served:
    """The same installation, caller and workspace over a store that knows none of the runs.

    What a state directory that was emptied or exchanged is: another router.
    """
    installation = served.installation
    run = installation.configuration().pin(installation.principal, served.request)
    ledgers = ReferenceStore(run.authority(), run.versions, toplevel, timedelta(days=7))
    tasks = LedgerTasks(ledgers.open(), Caller(installation.principal), lambda: NOW)
    return dataclasses.replace(served, tasks=tasks, ledgers=ledgers, router="f" * 32)


@pytest.fixture
def served(tmp_path: Path) -> Served:
    return serve(tmp_path / "g")


@pytest.fixture
def listening(served: Served) -> Iterator[Served]:
    with Listener(served.socket, served.tasks, timeout=5, router=served.router):
        yield served


def refused(operation: Callable[[], object], kind: type[Refused] = Refused) -> RouterError:
    """The error an operation is refused with. ``kind``: exactly how far the request got."""
    with pytest.raises(Refused) as no:
        operation()
    assert type(no.value) is kind, no.value
    return no.value.error


def test_the_interface_is_four_operations_with_their_contracts() -> None:
    assert list(OPERATIONS) == ["task_submit", "task_status", "task_result", "task_cancel"]
    assert {name: op.read_only for name, op in OPERATIONS.items()} == {
        "task_submit": False,
        "task_status": True,
        "task_result": True,
        "task_cancel": False,
    }
    for operation in OPERATIONS.values():
        # A closed contract in, a closed contract out: nothing rides along.
        assert operation.takes.model_config["extra"] == "forbid"
        assert operation.answers.model_config["extra"] == "forbid"
        assert 20 < len(operation.description) < 250


def test_an_operation_is_called_by_its_name_on_a_document(served: Served) -> None:
    document = served.request.model_dump(mode="json")
    accepted = call(served.tasks, "task_submit", document)
    assert isinstance(accepted, SubmitResponse) and accepted.created
    assert (accepted.state, accepted.mode) == (RunState.ACCEPTED, served.request.mode)
    again = call(served.tasks, "task_submit", document)
    assert isinstance(again, SubmitResponse)
    assert (again.run_id, again.created) == (accepted.run_id, False)

    status = call(served.tasks, "task_status", {"run_id": accepted.run_id})
    assert isinstance(status, RunStatus) and not status.result_available
    early = refused(lambda: call(served.tasks, "task_result", {"run_id": accepted.run_id}))
    assert (early.code, early.retryable, early.run_id) == (
        ErrorCode.NOT_READY,
        True,
        accepted.run_id,
    )
    stopped = call(served.tasks, "task_cancel", {"run_id": accepted.run_id, "reason": "typo"})
    assert isinstance(stopped, CancelResponse)
    assert (stopped.state, stopped.effective) == (RunState.CANCELLED, True)
    # Asked again, it is the same answer: the run was cancelled by its caller.
    assert call(served.tasks, "task_cancel", {"run_id": accepted.run_id}) == stopped


def test_what_is_not_an_operation_or_its_contract_is_refused(served: Served) -> None:
    document = served.request.model_dump(mode="json")
    for name in ("task_delete", "", "TASK_SUBMIT", None, 3):
        assert refused(lambda n=name: call(served.tasks, n, document)).code == (  # type: ignore[misc]
            ErrorCode.INVALID_REQUEST
        )
    for arguments in (None, [], "run", 7):
        no = refused(lambda a=arguments: call(served.tasks, "task_status", a))  # type: ignore[misc]
        assert (no.code, no.retryable) == (ErrorCode.INVALID_REQUEST, False)
    # A request cannot say who asks or what was approved: the contract is closed.
    for extra in ({"principal": {"id": "root"}}, {"tenant": "globex"}, {"approved": True}):
        no = refused(lambda e=extra: call(served.tasks, "task_submit", {**document, **e}))  # type: ignore[misc]
        assert no.code is ErrorCode.INVALID_REQUEST and next(iter(extra)) in no.message
    # What is wrong is said by field and rule. What was sent is not said back.
    secret = "s3cr3t-token-do-not-echo"
    bad = {**document, "task": {"text": secret}, "mode": secret, "project": secret.upper()}
    no = refused(lambda: call(served.tasks, "task_submit", bad))
    assert "mode" in no.message and "project" in no.message
    assert secret not in no.message and secret.upper() not in no.message
    assert refused(lambda: call(served.tasks, "task_status", {"run_id": "run_1"})).message == (
        "the arguments do not validate: run_id: string_pattern_mismatch"
    )


def test_a_run_is_its_callers_and_nobody_elses(served: Served) -> None:
    accepted = served.tasks.submit(served.request)
    bob = served.as_caller(Principal(id="bob", tenant="acme", auth="local_process"))
    elsewhere = served.as_caller(Principal(id="alice", tenant="globex", auth="local_process"))
    for other in (bob, elsewhere):
        for operation in (other.status, other.result, other.cancel):
            no = refused(lambda op=operation: op(accepted.run_id))  # type: ignore[misc]
            assert (no.code, no.message) == (ErrorCode.NOT_FOUND, "no such run")
        # And the same answer for a run that never was.
        assert refused(lambda o=other: o.status("run_" + "0" * 32)).message == "no such run"  # type: ignore[misc]
    assert served.tasks.status(accepted.run_id).state is RunState.ACCEPTED


def test_the_socket_carries_the_interface_as_it_is(listening: Served) -> None:
    front: Tasks = SocketTasks(listening.socket, timeout=5)
    accepted = front.submit(listening.request)
    assert accepted.created and accepted == listening.tasks.submit(listening.request).model_copy(
        update={"created": True}
    )
    assert front.submit(listening.request).created is False
    assert front.status(accepted.run_id) == listening.tasks.status(accepted.run_id)
    early = refused(lambda: front.result(accepted.run_id))
    assert (early.code, early.retryable, early.run_id) == (
        ErrorCode.NOT_READY,
        True,
        accepted.run_id,
    )
    # A refusal arrives as the router made it: the same key for another task.
    other = listening.request.model_dump(mode="json")
    other["task"] = {"jira_key": None, "text": "something else under the same key"}
    conflict = refused(lambda: front.submit(TaskRequest.parse(other)))
    assert conflict.code is ErrorCode.IDEMPOTENCY_CONFLICT and not conflict.retryable
    assert front.cancel(accepted.run_id, "enough").effective
    assert front.status(accepted.run_id).state is RunState.CANCELLED
    # What is not a run id is refused before anything is sent.
    assert refused(lambda: front.status("../../etc/passwd")).code is ErrorCode.INVALID_REQUEST
    # The socket is its user's alone.
    assert os.stat(listening.socket).st_mode & 0o777 == 0o600


def test_a_supervisor_that_is_not_there_is_a_blocker_and_nothing_else(served: Served) -> None:
    front = SocketTasks(served.socket, timeout=0.3)

    def unavailable() -> str:
        # Nothing left this process: no router can have acted on the request.
        no = refused(lambda: front.submit(served.request), Unsent)
        assert (no.code, no.retryable) == (ErrorCode.ROUTER_UNAVAILABLE, True)
        assert no.message.endswith("nothing was sent to a router")
        return no.message

    assert "no router is running" in unavailable()
    # Something else under the socket's name.
    served.socket.write_text("not a socket")
    assert "not a socket of this user" in unavailable()
    served.socket.unlink()
    # A socket nobody listens on any more.
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    with wire._address(served.socket) as address:
        stale.bind(address)
    stale.close()
    assert "no router answers" in unavailable()
    served.socket.unlink()
    # A directory others may write: whoever serves the socket there is not known.
    with Listener(served.socket, served.tasks, router=served.router):
        room = served.socket.parent
        room.chmod(0o770)
        assert "written by somebody else" in unavailable()
        # Nor would a supervisor listen there.
        with pytest.raises(OSError, match="not a directory of this user alone"):
            wire.make_room(served.installation.directory)
        room.chmod(0o700)
        assert front.submit(served.request).created


class Answering:
    """A socket that greets, and answers a connection's first line with what ``reply`` makes of it.

    ``reply`` gets an empty line from a connection that closed without asking.

    ``close`` ends the thread before it closes the socket. A socket closed
    under a thread that is on its way into ``accept`` leaves that thread with
    a descriptor's number, which the next socket of the process gets: it
    would then answer the connections of a later test's server.
    """

    def __init__(
        self, path: Path, reply: Callable[[bytes], bytes | None], greets: bytes | None = None
    ) -> None:
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        with wire._address(path) as address:
            self._server.bind(address)
        self._server.listen(4)
        self._reply = reply
        self._hello = wire.greeting(Served.router) if greets is None else greets
        self._closed = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._closed.is_set():
            try:
                connection, _ = self._server.accept()
            except OSError:
                return
            with connection, contextlib.suppress(OSError):
                if self._closed.is_set():
                    return
                connection.sendall(self._hello)
                line = connection.makefile("rb").readline()
                answer = self._reply(line)
                if answer is None:
                    self._closed.wait(1)
                else:
                    connection.sendall(answer)

    def close(self) -> None:
        self._closed.set()
        with contextlib.suppress(OSError):
            self._server.shutdown(socket.SHUT_RDWR)
        self._thread.join(timeout=10)
        assert not self._thread.is_alive()
        self._server.close()


def answering(
    path: Path, reply: Callable[[bytes], bytes | None], greets: bytes | None = None
) -> Answering:
    return Answering(path, reply, greets)


def test_an_answer_that_is_not_the_contract_is_not_taken(served: Served) -> None:
    front = SocketTasks(served.socket, timeout=0.3)
    accepted = served.tasks.submit(served.request)
    status = served.tasks.status(accepted.run_id).model_dump(mode="json")
    v = wire.PROTOCOL
    good = {"v": v, "outcome": "done", "result": accepted.model_dump(mode="json")}
    failed = refusal_of(ErrorCode.NOT_READY)

    def line(document: object) -> bytes:
        return json.dumps(document).encode() + b"\n"

    answers: list[tuple[bytes | None, ErrorCode, str]] = [
        (None, ErrorCode.ROUTER_UNAVAILABLE, "is not known"),
        (b"", ErrorCode.INTERNAL, "not one of its contracts"),
        (b"hello\n", ErrorCode.INTERNAL, "not one of its contracts"),
        (b"[1]\n", ErrorCode.INTERNAL, "not one of its contracts"),
        (line({**good, "v": v + 1}), ErrorCode.INTERNAL, "contracts"),
        (line({**good, "more": 1}), ErrorCode.INTERNAL, "contracts"),
        (line({**good, "outcome": "fine"}), ErrorCode.INTERNAL, "contracts"),
        # The answer of another operation.
        (line({**good, "result": status}), ErrorCode.INTERNAL, "contracts"),
        (line({"v": v, "outcome": "refused", "error": {}}), ErrorCode.INTERNAL, ""),
        (json.dumps(good).encode(), ErrorCode.INTERNAL, "contracts"),
        # The router says itself that it failed while it served the request:
        # that is no statement that nothing was done.
        (line({"v": v, "outcome": "unknown", "error": failed}), ErrorCode.INTERNAL, "failed while"),
        # And an internal error is never one, whatever it is sent as.
        (
            line({"v": v, "outcome": "refused", "error": refusal_of(ErrorCode.INTERNAL)}),
            ErrorCode.INTERNAL,
            "failed while",
        ),
    ]
    for answer, code, said in answers:
        server = answering(served.socket, lambda _, a=answer: a)  # type: ignore[misc]
        try:
            # The request left. What became of it is not known, and that is what is said.
            no = refused(lambda: front.submit(served.request), Unanswered)
            assert no.code is code and said in no.message, answer
            assert "is not known" in no.message and "same idempotency key" in no.message
            assert "nothing was" not in no.message
        finally:
            server.close()
            served.socket.unlink()
    # A refusal is the router's statement about the request, and is taken as that.
    server = answering(
        served.socket, lambda _: line({"v": v, "outcome": "refused", "error": failed})
    )
    try:
        assert refused(lambda: front.submit(served.request)).code is ErrorCode.NOT_READY
    finally:
        server.close()
        served.socket.unlink()
    # And the contract, whole and on one line, is taken.
    server = answering(served.socket, lambda _: line(good))
    try:
        assert front.submit(served.request) == accepted
    finally:
        server.close()


def refusal_of(code: ErrorCode) -> dict[str, Any]:
    return {
        "contract_version": "1",
        "code": code.value,
        "message": "as the router says it",
        "retryable": False,
    }


def test_nothing_is_sent_before_the_router_has_said_which_one_it_is(served: Served) -> None:
    """The supervisor speaks first. A front end that is not greeted, or is greeted by the
    wrong router, has sent nothing, and says so."""
    seen: list[bytes] = []

    def note(line: bytes) -> bytes:
        seen.append(line)
        return b"{}\n"

    greetings: list[tuple[bytes, str]] = [
        (b"", "greeted"),
        (b"hello\n", "does not speak protocol"),
        (b'{"v": 1, "ok": true}\n', "does not speak protocol"),
        (
            json.dumps({"v": wire.PROTOCOL + 1, "router": served.router}).encode() + b"\n",
            "protocol",
        ),
        (json.dumps({"v": wire.PROTOCOL, "router": "me"}).encode() + b"\n", "protocol"),
        (json.dumps({"v": wire.PROTOCOL, "router": served.router, "x": 1}).encode() + b"\n", "p"),
    ]
    for hello, said in greetings:
        server = answering(served.socket, note, greets=hello)
        try:
            no = refused(
                lambda: SocketTasks(served.socket, timeout=0.3).submit(served.request), Unsent
            )
            assert said in no.message and no.message.endswith("nothing was sent to a router")
        finally:
            server.close()
            served.socket.unlink()
    other = "f" * 32
    with Listener(served.socket, served.tasks, router=served.router):
        # A router that was not meant is not asked: it would not know the key.
        meant = SocketTasks(served.socket, timeout=2, router=other)
        no = refused(lambda: meant.submit(served.request), Unsent)
        assert other in no.message and served.router in no.message
        assert "would start there anew" in no.message
        # The first router that greets is the one that stays meant.
        front = SocketTasks(served.socket, timeout=2)
        assert front.router is None
        assert front.submit(served.request).created and front.router == served.router
    with Listener(served.socket, served.tasks, router=other):
        assert other in refused(lambda: front.submit(served.request), Unsent).message
    assert not any(seen) and len(served.ledgers._state.runs) == 1


def test_the_sockets_place_follows_from_the_installations_name_and_the_users_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "alice"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    place = wire.socket_of("some/installation")
    assert place.parent.parent == home / ".local/state/agent-router/run"
    assert place.name == wire.SOCKET_FILE and len(place.parent.name) == 32
    # The name, said in full or from where one stands, is one name.
    assert wire.socket_of(tmp_path / "some/installation") == place
    assert wire.socket_of("some/installation/") == place
    assert wire.socket_of("some/other") != place
    # What a client may or may not hand on to a program it starts changes nothing
    # (Codex hands on HOME and little else).
    for name in ("XDG_STATE_HOME", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "TMPDIR"):
        monkeypatch.setenv(name, str(tmp_path / "elsewhere"))
        assert wire.socket_of("some/installation") == place
    monkeypatch.setenv("AGENT_ROUTER_CONFIG_DIR", str(tmp_path / "some/installation"))
    assert wire.socket_of(None) == place
    # Asking where it is makes nothing.
    assert not (home / ".local").exists()
    before = os.umask(0o022)
    try:
        assert wire.make_room("some/installation") == place
    finally:
        os.umask(before)
    for made in (place.parent, place.parent.parent, home / ".local"):
        assert made.stat().st_mode & 0o777 == 0o700, made
    assert wire.make_room("some/installation") == place
    # A directory there that others can enter is not one a front end would ask in.
    place.parent.chmod(0o750)
    with pytest.raises(OSError, match="not a directory of this user alone"):
        wire.make_room("some/installation")
    place.parent.rmdir()
    place.parent.symlink_to(tmp_path)
    with pytest.raises(OSError, match="not a directory of this user alone"):
        wire.make_room("some/installation")


def test_a_router_has_one_name_for_as_long_as_it_keeps_its_runs(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    name = wire.identity(state)
    assert len(name) == 32 and int(name, 16) >= 0
    assert wire.identity(state) == name
    kept = state / wire.IDENTITY_FILE
    assert kept.stat().st_mode & 0o777 == 0o600
    # Another store, another name.
    other = tmp_path / "other"
    other.mkdir()
    assert wire.identity(other) != name
    # What is there and is not a name is not taken for one, and not replaced.
    kept.write_text("alice\n")
    with pytest.raises(ValueError, match="does not hold a router's name"):
        wire.identity(state)
    kept.unlink()
    kept.symlink_to(other / wire.IDENTITY_FILE)
    with pytest.raises(OSError):
        wire.identity(state)
    with pytest.raises(ValueError, match="32 hexadecimal"):
        Listener(tmp_path / "s.sock", None, router="alice")  # type: ignore[arg-type]


def test_a_name_is_there_whole_or_not_at_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's case: stopped right after the file of the name had appeared, empty."""
    state = tmp_path / "state"
    state.mkdir()

    def stopped(*_: Any, **__: Any) -> None:
        raise KeyboardInterrupt

    # Stopped at every step of making it: nothing has the name's place, and nothing is left.
    for step in ("fsync", "link"):
        with monkeypatch.context() as patched:
            patched.setattr(os, step, stopped)
            with pytest.raises(KeyboardInterrupt):
                wire.identity(state)
        assert list(state.iterdir()) == []
    # So the next start makes it, as if nothing had been.
    name = wire.identity(state)
    assert [path.name for path in state.iterdir()] == [wire.IDENTITY_FILE]
    assert (state / wire.IDENTITY_FILE).read_text() == name + "\n"
    # Several starts at once make one name between them.
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    found: list[str] = []
    threads = [
        threading.Thread(target=lambda: found.append(wire.identity(fresh))) for _ in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(found) == 8 and len(set(found)) == 1
    assert [path.name for path in fresh.iterdir()] == [wire.IDENTITY_FILE]
    # A file that is there and holds no name was not left by a start, and is not replaced.
    (state / wire.IDENTITY_FILE).write_text("")
    with pytest.raises(ValueError, match="does not hold a router's name"):
        wire.identity(state)


def exchange(path: Path, request: bytes) -> Any:
    """What the supervisor's socket says to raw bytes, after its greeting.

    ``None``: it closed without a word.
    """
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(5)
        with wire._address(path) as address:
            connection.connect(address)
        try:
            lines = connection.makefile("rb")
            hello = lines.readline()
            if not hello:
                return None
            assert json.loads(hello) == {"v": wire.PROTOCOL, "router": Served.router}
            connection.sendall(request)
            line = lines.readline()
        except (BrokenPipeError, ConnectionResetError):
            return None
    return json.loads(line) if line else None


def test_the_supervisor_answers_a_request_and_only_a_request(listening: Served) -> None:
    arguments = listening.request.model_dump(mode="json")
    v = wire.PROTOCOL
    good = {"v": v, "op": "task_submit", "arguments": arguments}
    answer = exchange(listening.socket, json.dumps(good).encode() + b"\n")
    assert answer["outcome"] == "done" and set(answer) == {"v", "outcome", "result"}
    run_id = answer["result"]["run_id"]

    def error(document: object) -> RouterError:
        said = exchange(listening.socket, json.dumps(document).encode() + b"\n")
        # Each of these was not carried out, and the router says so.
        assert said["outcome"] == "refused" and set(said) == {"v", "outcome", "error"}
        return RouterError.parse(said["error"])

    assert error({**good, "v": v - 1}).message == f"this router speaks protocol {v}"
    assert error([good]).code is ErrorCode.INVALID_REQUEST
    assert error({"v": v, "op": "task_submit"}).message == "a request is v, op and arguments"
    # Nothing a request says names its caller: there is no place for it.
    for extra in ({"caller": "root"}, {"principal": {"id": "bob", "tenant": "acme"}}):
        assert error({**good, **extra}).message == "a request is v, op and arguments"
    assert error({**good, "op": "recover"}).message == "no such operation"
    assert error({**good, "arguments": {**arguments, "principal": "root"}}).code is (
        ErrorCode.INVALID_REQUEST
    )
    assert exchange(listening.socket, b"not json\n")["error"]["code"] == "invalid_request"
    # A line that is too long is not read to its end.
    long = exchange(listening.socket, b"x" * (wire.MAX_REQUEST + 2))
    assert long["error"]["message"] == "a request is one line of JSON"
    # The run of the first request is the only one there is.
    assert listening.tasks.status(run_id).state is RunState.ACCEPTED
    assert len(listening.ledgers._state.runs) == 1


def test_only_the_owning_user_is_answered(
    listening: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller is who the system says is at the other end, never who a request says."""
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with left, right:
        assert wire.peer_uid(left) == os.geteuid()
    front = SocketTasks(listening.socket, timeout=2)
    assert front.submit(listening.request).created
    request = {"v": wire.PROTOCOL, "op": "task_status", "arguments": {"run_id": "run_" + "0" * 32}}
    # Somebody else, and nobody the system can name: both are not this user.
    for peer, said in ((os.geteuid() + 1, "another user"), (None, "needs Linux")):
        monkeypatch.setattr(wire, "peer_uid", lambda _, peer=peer: peer)
        # The front end does not talk to a socket it cannot tell is its user's ...
        no = refused(lambda: front.status("run_" + "0" * 32), Unsent)
        assert no.code is ErrorCode.ROUTER_UNAVAILABLE and said in no.message
        # ... and the supervisor closes on such a peer without an answer.
        assert exchange(listening.socket, json.dumps(request).encode() + b"\n") is None


def test_a_system_that_names_no_peer_gets_no_listener(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delattr(socket, "SO_PEERCRED")
    with pytest.raises(OSError, match="needs Linux"):
        Listener(served.socket, served.tasks, router=served.router)
    assert not served.socket.exists()
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with left, right:
        assert wire.peer_uid(left) is None


def test_a_listener_closes_its_socket_when_no_thread_waits_on_it_any_more(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A descriptor's number goes to the next socket of the process.

    A thread that is on its way into the wait for a connection when the
    socket is closed arrives there with the number, and would take the
    connections of whatever socket has it by then: the listener of the next
    test here, and its answers came from this one's store. So the wait is
    ended first, and the socket closed when the thread is gone.
    """
    listener = Listener(served.socket, served.tasks, router=served.router)
    waited: list[bool] = []
    plain = socket.socket.close

    def close(self: socket.socket) -> None:
        if self is listener._socket:
            waited.append(listener._thread.is_alive())
        plain(self)

    monkeypatch.setattr(socket.socket, "close", close)
    listener.close()
    assert waited == [False] and not served.socket.exists()
    # One listener after another at one place, each with a store of its own:
    # whoever asks is answered by the one that is there.
    monkeypatch.undo()
    for number in range(40):
        name = f"{number:032x}"
        with Listener(served.socket, served.tasks, router=name):
            front = SocketTasks(served.socket, timeout=5)
            refused(lambda front=front: front.status("run_" + "0" * 32))
            assert front.router == name
    # The reviewer's case: the thread is held on its way into the wait for
    # longer than a listener waits for it. Then the socket is not closed: that
    # is an error, the number stays this listener's, and it can be closed later.
    gate, arrived = threading.Event(), threading.Event()
    accept = socket.socket.accept

    def held_back(self: socket.socket) -> Any:
        arrived.set()
        gate.wait()
        return accept(self)

    monkeypatch.setattr(socket.socket, "accept", held_back)
    monkeypatch.setattr(wire, "LINGER_S", 0.2)
    late = Listener(served.socket, served.tasks, router=served.router)
    assert arrived.wait(5)
    with pytest.raises(OSError, match="has not ended") as kept:
        late.close()
    assert kept.value.errno == errno.EBUSY and late._thread.is_alive()
    assert late._socket.fileno() != -1 and served.socket.exists()
    gate.set()
    late.close()
    assert not late._thread.is_alive() and late._socket.fileno() == -1
    assert not served.socket.exists()


def test_one_deadline_covers_the_whole_exchange(served: Served) -> None:
    """A router that keeps sending a little is not waited for longer than one that is silent."""
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    with wire._address(served.socket) as address:
        server.bind(address)
    server.listen(1)

    def drip() -> None:
        connection, _ = server.accept()
        with connection, contextlib.suppress(OSError):
            connection.sendall(wire.greeting(served.router))
            connection.makefile("rb").readline()
            for _ in range(40):
                connection.sendall(b" ")
                time.sleep(0.05)

    threading.Thread(target=drip, daemon=True).start()
    try:
        began = time.monotonic()
        no = refused(
            lambda: SocketTasks(served.socket, timeout=0.3).submit(served.request), Unanswered
        )
        assert time.monotonic() - began < 1.0
        assert no.code is ErrorCode.ROUTER_UNAVAILABLE and "did not answer in time" in no.message
    finally:
        server.close()


class Late:
    """Tasks whose first submission is carried out at once and answered too late."""

    def __init__(self, tasks: Tasks, delay: float) -> None:
        self._tasks = tasks
        self._delay = delay
        self.submissions = 0

    def submit(self, request: TaskRequest) -> SubmitResponse:
        answer = self._tasks.submit(request)
        self.submissions += 1
        if self.submissions == 1:
            time.sleep(self._delay)
        return answer

    def __getattr__(self, name: str) -> Any:
        return getattr(self._tasks, name)


def test_a_lost_answer_is_an_unknown_outcome_and_the_same_key_finds_the_run(
    served: Served,
) -> None:
    """The reviewer's case: the router took the task and the answer did not arrive."""
    with Listener(served.socket, Late(served.tasks, 0.8), timeout=5, router=served.router):
        no = refused(
            lambda: SocketTasks(served.socket, timeout=0.2).submit(served.request), Unanswered
        )
        assert no.retryable and "is not known" in no.message
        # The run is there. Asking again with the same key is that run, and no second one.
        again = SocketTasks(served.socket, timeout=5).submit(served.request)
        assert not again.created
        assert list(served.ledgers._state.runs) == [again.run_id]


def test_a_front_end_finds_the_supervisor_whatever_its_documents_say(
    listening: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing an operator saves hides the runs a supervisor still serves.

    The reviewer's case is the last one: a state directory the running router
    refuses to move to. The supervisor goes on with the configuration it
    admitted, and a front end goes on finding it.
    """
    monkeypatch.delenv("AGENT_ROUTER_CONFIG_DIR", raising=False)
    installation = listening.installation
    directory = str(installation.directory)
    store = installation.store()
    accepted = supervisor(directory, timeout=5).submit(listening.request)

    def followed() -> bool:
        return supervisor(directory, timeout=5).status(accepted.run_id).state is RunState.ACCEPTED

    moved = str(installation.directory.parent / "moved")
    installation.rewrite(BINDINGS_FILE, lambda local: local.update(state_dir=moved))
    # The running router refuses the move and keeps the state directory it has.
    assert [problem.where for problem in store.reload().problems] == ["state_dir"]
    assert store.current.bindings.state_dir == str(installation.state)
    assert followed()
    for state in (None, "relative/state", 7):
        installation.rewrite(
            BINDINGS_FILE, lambda local, state=state: local.update(state_dir=state)
        )
        assert store.reload().problems and followed()
    installation.rewrite(BINDINGS_FILE, lambda local: local.update(projects="none"))
    assert store.reload().problems and followed()
    for name in (REGISTRY_FILE, TRUSTED_POLICY_FILE):
        (installation.directory / name).write_text("contract_version: 99\nmodels: {broken\n")
        assert store.reload().problems and followed()
    (installation.directory / BINDINGS_FILE).unlink()
    # Nothing of the installation has to be writable: root may keep it for the user.
    assert not any(path.is_socket() for path in installation.directory.iterdir())
    installation.directory.chmod(0o500)
    assert followed()
    installation.directory.chmod(0o700)
    assert supervisor(directory, timeout=5).cancel(accepted.run_id, "enough").effective
    # The directory is the installation's name, relative or not, and nothing else is read.
    monkeypatch.chdir(installation.directory.parent)
    assert supervisor(installation.directory.name, timeout=5).status(accepted.run_id)
    monkeypatch.setenv("AGENT_ROUTER_CONFIG_DIR", directory)
    assert supervisor(None, timeout=5).status(accepted.run_id)
    assert wire.directory(None) == installation.directory


class Breaks:
    """Tasks that keep a submission and then fail before they can answer."""

    def __init__(self, tasks: Tasks, error: Exception) -> None:
        self._tasks = tasks
        self._error = error

    def submit(self, request: TaskRequest) -> SubmitResponse:
        self._tasks.submit(request)
        raise self._error

    def __getattr__(self, name: str) -> Any:
        return getattr(self._tasks, name)


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("the receipt could not be made"),
        Refused(
            RouterError(
                contract_version="1", code=ErrorCode.INTERNAL, message="broke", retryable=False
            )
        ),
    ],
    ids=["an exception", "an internal error"],
)
def test_a_router_that_failed_while_it_served_does_not_say_nothing_happened(
    served: Served, error: Exception
) -> None:
    """The reviewer's case: the run was recorded, and then the service failed."""
    with Listener(served.socket, Breaks(served.tasks, error), router=served.router):
        said = exchange(
            served.socket,
            json.dumps(
                {
                    "v": wire.PROTOCOL,
                    "op": "task_submit",
                    "arguments": served.request.model_dump(mode="json"),
                }
            ).encode()
            + b"\n",
        )
        assert said["outcome"] == "unknown" and said["error"]["code"] == "internal"
        no = refused(
            lambda: SocketTasks(served.socket, timeout=5).submit(served.request), Unanswered
        )
        assert "is not known" in no.message and "nothing was" not in no.message
    assert len(served.ledgers._state.runs) == 1
    # The same key, asked of the same router, is that run.
    with Listener(served.socket, served.tasks, router=served.router):
        again = SocketTasks(served.socket, timeout=5, router=served.router).submit(served.request)
        assert not again.created and list(served.ledgers._state.runs) == [again.run_id]


def test_a_receipt_that_cannot_be_put_into_words_is_an_unknown_outcome(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's case: the run is kept, and its receipt cannot be serialized."""

    def unspeakable(self: Any, **_: Any) -> Any:
        raise TypeError("not serializable")

    request = json.dumps(
        {
            "v": wire.PROTOCOL,
            "op": "task_submit",
            "arguments": served.request.model_dump(mode="json"),
        }
    ).encode()
    with monkeypatch.context() as patched:
        patched.setattr(SubmitResponse, "model_dump", unspeakable)
        said = json.loads(wire.answer(served.tasks, request))
    assert said["outcome"] == "unknown" and said["error"]["code"] == "internal"
    assert "is not known" in said["error"]["message"]
    (run_id,) = served.ledgers._state.runs
    again = json.loads(wire.answer(served.tasks, request))
    assert again["outcome"] == "done"
    assert (again["result"]["run_id"], again["result"]["created"]) == (run_id, False)


def test_a_home_deep_in_the_tree_has_a_socket_all_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not os.path.isdir("/proc/self/fd"):
        pytest.skip("needs /proc/self/fd")
    home = tmp_path / ("deep-" * 20) / "home"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    served = serve(tmp_path / "g")
    assert len(os.fsencode(str(served.socket))) > 108
    with Listener(served.socket, served.tasks, router=served.router):
        assert SocketTasks(served.socket, timeout=5).submit(served.request).created
        assert os.stat(served.socket).st_mode & 0o777 == 0o600
    assert not served.socket.exists()


def test_a_socket_that_is_taken_is_not_taken_over(listening: Served) -> None:
    with pytest.raises(OSError):
        Listener(listening.socket, listening.tasks, router=listening.router)
    assert SocketTasks(listening.socket, timeout=5).submit(listening.request).created


def test_whoever_asks_is_told_the_router_before_a_submission_is_sent(served: Served) -> None:
    """What a hook writes down then is there when the router has the request, and not later."""
    order: list[str] = []

    class Arrives:
        def submit(self, request: TaskRequest) -> SubmitResponse:
            order.append("arrived")
            return served.tasks.submit(request)

        def status(self, run_id: str) -> Any:
            order.append("status")
            return served.tasks.status(run_id)

    def full(_: str) -> None:
        raise OSError(28, "No space left on device")

    with Listener(served.socket, Arrives(), timeout=5, router=served.router):
        tasks = SocketTasks(served.socket, timeout=5, greeted=order.append)
        answer = tasks.submit(served.request)
        assert order == [served.router, "arrived"]
        # Only a submission can start something: nothing else is announced.
        tasks.status(answer.run_id)
        assert order[2:] == ["status"]
        # Whoever cannot write it down sends nothing.
        refusing = SocketTasks(served.socket, timeout=5, greeted=full)
        with pytest.raises(Unsent) as unsent:
            refusing.submit(served.installation.request(idempotency_key="another-request-1"))
        assert unsent.value.error.message == (
            "the request could not be noted before it was sent (No space left on device); "
            "nothing was sent to a router"
        )
        assert order.count("arrived") == 1 and len(served.ledgers._state.runs) == 1
        # The supervisor of an installation hands it on.
        asked = supervisor(served.installation.directory, timeout=5, greeted=order.append)
        asked.status(answer.run_id)
        assert order[-1] == "status"


class Kept:
    """Tasks whose ledger holds a result an earlier version of the router kept."""

    def __init__(self, tasks: Tasks, kept: TaskResult) -> None:
        self._tasks = tasks
        self.kept = kept

    def result(self, run_id: str) -> TaskResult:
        return self.kept

    def __getattr__(self, name: str) -> Any:
        return getattr(self._tasks, name)


def test_a_result_kept_before_a_rule_comes_over_the_socket_as_it_was_kept(served: Served) -> None:
    """A split run completed before its parts were owed reviews (ADR 0022) is read by the front
    end as the ledger reads it, not refused as a new decision would be."""
    from test_scenarios import _before_parts

    document = json.loads(
        (ROOT / "fixtures/v1/valid/TaskResult/execute-accepted.json").read_text(encoding="utf-8")
    )
    kept = _before_parts(document)
    with pytest.raises(ValidationError):
        TaskResult.parse(kept)
    recorded = TaskResult.recorded(kept)
    with Listener(served.socket, Kept(served.tasks, recorded), timeout=5, router=served.router):
        assert SocketTasks(served.socket, timeout=5).result(recorded.run_id) == recorded
