"""Credential references, resolved at the moment of use and nowhere else.

Configuration holds references, never values. A value is read here, handed to
the one caller that needs it, and is not stored, logged or put in a message.
A native login is not a value the router can hold at all: it stays inside the
vendor's own client, and asking this module for it is an error by design.

A ``vault:`` reference is read by a program the operator names in the local
bindings (``LocalBindings.vault``, ADR 0027), each time it is used.
"""

from __future__ import annotations

import contextlib
import json
import os
import pwd
import re
import stat
import unicodedata
from collections.abc import Callable, Mapping
from pathlib import Path

from ..basics import PATH
from ..contracts.project import EndpointBinding, LocalBindings, VaultBinding
from ..runtime import process
from .documents import Problem, close, read_descriptor
from .repository import walk_program
from .snapshot import BINDINGS_FILE, REGISTRY_FILE, Snapshot

#: Looks up a reference of one scheme (``vault``, ``keyring``) in the installation's store.
Provider = Callable[[str], str]

_MAX_SECRET_BYTES = 16 * 1024

#: How long a vault program has to print a value, when its binding does not say.
VAULT_SECONDS = 10
#: A name of a ``vault:`` reference's path, or its field: one an option cannot be read from.
_NAME = r"[A-Za-z0-9_][A-Za-z0-9_.@:-]*"
_VAULT = re.compile(rf"({_NAME}(?:/{_NAME})*)#({_NAME})")
#: What a vault value may not hold: a control character, or a line or paragraph separator.
_NOT_ONE_LINE = frozenset(("Cc", "Zl", "Zp"))
#: Why a ``vault:`` reference is not read for any other use (ADR 0027).
GIVEN_AWAY = (
    "a vault: reference is read only for an endpoint reached through the router over HTTP: "
    "its value goes into the router's own Authorization header, and to no other program"
)
#: Why the credential of an endpoint that is not used (``surface.misbound``) is not read.
UNUSED = "the endpoint is not used, so its credential is not read"
#: Why a credential is not sent: what an ``Authorization`` header can carry.
UNSENDABLE = "an Authorization header cannot carry it: only visible ASCII, with no space"


class CredentialError(Exception):
    """A reference that cannot be resolved here. The message never contains a value."""


class Secret:
    """A resolved value that does not show itself by accident."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def within(self, text: str) -> bool:
        """Whether the value is in a text: as it is, as a JSON string writes it, or as Python
        shows it as a string or as bytes (as a log of a library may)."""
        return any(form in text for form in _forms(self._value))

    def __repr__(self) -> str:
        return "Secret(<hidden>)"

    __str__ = __repr__


def _forms(value: str) -> set[str]:
    """The ways a value is written into a text by what the router and its libraries use."""
    forms = {
        value,
        json.dumps(value, ensure_ascii=False)[1:-1],
        json.dumps(value)[1:-1],
        repr(value)[1:-1],
    }
    with contextlib.suppress(UnicodeEncodeError):
        forms.add(repr(value.encode())[2:-1])
    return {form for form in forms if form}


def unsendable(value: str) -> bool:
    """Whether a credential is something an ``Authorization`` header cannot carry: anything
    but visible ASCII (no space, no control character, nothing beyond ASCII)."""
    return not all("!" <= character <= "~" for character in value)


def own(value: object) -> Secret | None:
    """The router's own copy of a credential's value, taken once. ``None``: there is none.

    A resolver is somebody's code, and what it returns may be more than a
    value: a ``Secret`` of a kind of its own, which reads its store each time
    it is asked, or fails when it is. What a decision is made with is read
    from it here, once, into a ``Secret`` that is nothing but that text. It is
    a text with something in it that can be written as UTF-8, which is what a
    mark of it is made of and what is sent. Whatever reading it raises is the
    caller's to take as a credential that was not read.
    """
    if not isinstance(value, Secret):
        return None
    found = value.reveal()
    if not isinstance(found, str):
        return None
    text = str.__str__(found)
    if not text:
        return None
    text.encode()
    return Secret(text)


def _from_file(path: str) -> str:
    """A credential from a file of its owner alone: the opened file is judged and read.

    The path may lead through symbolic links, as mounted secrets do. What counts
    is the file it ends at: that one is opened, judged and read, by one
    descriptor.
    """
    unreadable = "the credential file is missing or unreadable"
    try:
        handle = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        raise CredentialError(unreadable) from None
    try:
        status = os.fstat(handle)
        if not stat.S_ISREG(status.st_mode):
            raise CredentialError("the credential file is not a regular file")
        if status.st_uid not in (0, os.geteuid()):
            raise CredentialError("the credential file belongs to another user")
        if status.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise CredentialError("the credential file is accessible to group or others")
        data = read_descriptor(handle, _MAX_SECRET_BYTES)
    except OSError:
        raise CredentialError(unreadable) from None
    finally:
        close(handle)
    if len(data) > _MAX_SECRET_BYTES:
        raise CredentialError("the credential file is too large to be a credential")
    try:
        return data.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise CredentialError("the credential file is not text") from None


def vault_parts(rest: str) -> tuple[str, str]:
    """The path and the field a ``vault:`` reference names (what follows ``vault:``).

    Each is a name, or names joined by single ``/`` for the path, that begins
    with a letter, a digit or ``_``: never one a program could read as an
    option, and never one with a space, a line break or a ``#``. A field is not
    guessed: a reference without one is refused. Raises ``CredentialError``.
    """
    found = _VAULT.fullmatch(rest)
    if found is None:
        if "#" not in rest:
            raise CredentialError("a vault reference names its field: vault:<path>#<field>")
        raise CredentialError(
            "a vault reference is vault:<path>#<field>, each name of it beginning with a "
            "letter, a digit or '_'"
        )
    return found.group(1), found.group(2)


def _account() -> tuple[str, str] | None:
    """The router's user as the account database lists it: its name and its home."""
    try:
        found = pwd.getpwuid(os.geteuid())
    except KeyError:
        return None
    return found.pw_name, found.pw_dir


def _program_environment() -> dict[str, str]:
    """All a vault program is given: where programs are, its user, its home and a language.

    The user and the home are the account database's, not the environment's:
    a front end that started the supervisor with another ``HOME`` does not
    send the program to look for its login there. Nothing of the environment
    of whoever started the router, no ``VAULT_*`` variable among it, and
    nothing of a run's: the program finds its store and its login in its own
    files. Raises ``CredentialError`` when the user is not listed.
    """
    account = _account()
    if account is None or not os.path.isabs(account[1]):
        raise CredentialError(
            "the vault program is not used: the account database gives the router's user no home"
        )
    name, home = account
    return {"PATH": PATH, "HOME": home, "USER": name, "LOGNAME": name, "LANG": "C.UTF-8"}


def _ran(ended: process.Ended, seconds: int) -> None:
    """Whether a vault program ran to its end by itself, with everything it started ended,
    and status 0. Raises ``CredentialError``, naming the way it failed."""
    if ended.refused is not None:
        raise CredentialError(f"the vault program was not started ({ended.refused})")
    if ended.unstarted is not None:
        raise CredentialError(f"the vault program could not be started ({ended.unstarted})")
    if ended.how == "timeout":
        raise CredentialError(
            f"the vault program did not finish within {seconds} s of its supervisor's start"
        )
    if ended.how == "overflow":
        raise CredentialError(f"the vault program printed more than {_MAX_SECRET_BYTES} bytes")
    if ended.how != "exited":
        raise CredentialError("the vault program was ended before it finished")
    if ended.left is None:
        # Its supervisor said nothing of the end, or could not be reaped: nothing is known.
        raise CredentialError("how the vault program and what it started ended is not known")
    if ended.left:
        raise CredentialError("what the vault program started could not all be ended")
    if ended.signal is not None:
        raise CredentialError(f"the vault program was ended by signal {ended.signal}")
    if ended.exit is None:
        raise CredentialError("how the vault program ended is not known")
    if ended.exit != 0:
        raise CredentialError(f"the vault program exited with status {ended.exit}")


def _from_program(binding: VaultBinding, rest: str, *, private_groups: bool) -> str:
    """A credential the operator's vault program prints, read now (ADR 0027).

    The program is walked first (``walk_program``) and started by its whole
    path, with the reference's path and field as two arguments, no shell, the
    environment of ``_program_environment``, nothing on its standard input,
    and in ``/``. It runs under the runtimes' supervisor (``runtime.process``):
    a child subreaper, so that everything it starts ends with it, whatever
    session it made for itself, and its end is said. Its standard error is
    read and dropped: it may hold anything. It has ``timeout_seconds`` to
    print at most what a credential file may hold and to end with status 0,
    with nothing it started left. Its output without one trailing line end is
    the value: one line of UTF-8 text with no control character and no line
    or paragraph separator. A refusal says which way it failed, and never
    what it printed.
    """
    path, field = vault_parts(rest)
    why = walk_program(binding.program, private_groups=private_groups)
    if why is not None:
        raise CredentialError(f"the vault program is not used: {why}")
    environment = _program_environment()
    seconds = binding.timeout_seconds or VAULT_SECONDS
    printed = bytearray()
    ended = process.run(
        [binding.program, path, field],
        environment=environment,
        directory=Path("/"),
        said=Path(os.devnull),
        limits=process.Limits(
            seconds=seconds,
            grace=0,
            output_bytes=_MAX_SECRET_BYTES,
            line_bytes=_MAX_SECRET_BYTES,
            error_bytes=0,
        ),
        line=lambda _line: None,
        raw=printed.extend,
    )
    _ran(ended, seconds)
    output = bytes(printed)
    if output.endswith(b"\n"):
        output = output[:-1]
    if not output:
        raise CredentialError("the vault program printed nothing")
    try:
        text = output.decode("utf-8")
    except UnicodeDecodeError:
        raise CredentialError(
            "the vault program printed something that is not UTF-8 text"
        ) from None
    if any(unicodedata.category(character) in _NOT_ONE_LINE for character in text):
        raise CredentialError(
            "the vault program printed more than one line, or a control character"
        )
    return text


def vault_held_back(binding: EndpointBinding) -> bool:
    """Whether an endpoint's credential is a ``vault:`` reference that is not read for it.

    A vault value goes to no program on this machine (ADR 0027): not to a
    server the router starts on its standard input (it is given its
    credential in its environment), and not to a client that is handed the
    endpoint whole. Only an endpoint reached through the router over HTTP,
    whose credential goes into the router's own ``Authorization`` header, has
    its ``vault:`` credential read.
    """
    if binding.credential is None or not binding.credential.startswith("vault:"):
        return False
    return binding.transport == "stdio" or not binding.through_router


def resolve(
    reference: str,
    *,
    bindings: LocalBindings | None = None,
    environ: Mapping[str, str] | None = None,
    providers: Mapping[str, Provider] | None = None,
    to_a_program: bool = False,
) -> Secret:
    """The value behind a reference. Raises ``CredentialError``.

    ``bindings`` are this machine's: a ``vault:`` reference is read by the
    program they name (``LocalBindings.vault``), run now. ``to_a_program``:
    the value is to be given to another program (a model's key, to its
    client), and a ``vault:`` one is refused without running anything.
    """
    scheme, _, rest = reference.partition(":")
    if scheme == "native":
        raise CredentialError("a native login stays inside its runtime; the router never reads it")
    if scheme == "vault" and to_a_program:
        raise CredentialError(GIVEN_AWAY)
    if scheme == "env":
        value = (os.environ if environ is None else environ).get(rest, "")
    elif scheme == "file":
        value = _from_file(rest)
    elif scheme == "vault" and bindings is not None and bindings.vault is not None:
        value = _from_program(bindings.vault, rest, private_groups=bindings.private_groups is True)
    elif scheme in (providers or {}):
        try:
            value = (providers or {})[scheme](rest)
        except Exception:
            raise CredentialError(f"the '{scheme}' store did not return the credential") from None
    elif scheme == "vault":
        raise CredentialError(
            "this installation has no store for 'vault' references: no vault program is bound"
        )
    else:
        raise CredentialError(f"this installation has no store for '{scheme}' references")
    if not value:
        raise CredentialError("the reference resolves to nothing")
    return Secret(value)


def readiness_problems(
    snapshot: Snapshot,
    *,
    environ: Mapping[str, str] | None = None,
    providers: Mapping[str, Provider] | None = None,
) -> list[Problem]:
    """What this machine lacks to run what its configuration enables.

    Unlike a ``ConfigError`` this depends on the machine's state at this moment:
    an environment variable, a file, a login's home. Every credential an enabled
    model or an endpoint refers to must resolve, and every bound native login
    must have a home that is the operator's. Whether the vendor's client is
    really signed in there is its adapter's question (TCD-64).
    """
    problems: list[Problem] = []

    def check(
        document: str,
        where: str,
        reference: str,
        *,
        to_a_program: bool = False,
        header: bool = False,
    ) -> None:
        try:
            value = resolve(
                reference,
                bindings=snapshot.bindings,
                environ=environ,
                providers=providers,
                to_a_program=to_a_program,
            )
        except CredentialError as error:
            problems.append(Problem(document, where, str(error)))
            return
        if header and unsendable(value.reveal()):
            # As the connection would find it before it is made (``endpoint._headers``).
            problems.append(Problem(document, where, f"the credential is not sent: {UNSENDABLE}"))

    unusable = snapshot.unusable()
    for index, entry in enumerate(snapshot.registry.models):
        if entry.enabled and entry.id not in unusable and entry.auth.mode == "api_key":
            # A model's key is given to its client.
            where = f"models/{index}/auth/credential"
            check(REGISTRY_FILE, where, entry.auth.credential, to_a_program=True)
    # Here and not above: the judgement of a binding is the broker's, which reads this module.
    from ..tools.surface import misbound

    for index, endpoint in enumerate(snapshot.bindings.endpoints):
        where = f"endpoints/{index}/credential"
        if vault_held_back(endpoint):
            problems.append(Problem(BINDINGS_FILE, where, GIVEN_AWAY))
        elif endpoint.credential is not None and (wrong := misbound(endpoint)) is not None:
            # As a run finds it: an endpoint that is not used has its credential not read.
            problems.append(Problem(BINDINGS_FILE, where, f"{UNUSED}: {wrong}"))
        elif endpoint.credential is not None:
            http = endpoint.transport != "stdio"
            check(BINDINGS_FILE, where, endpoint.credential, header=http)
    for index, identity in enumerate(snapshot.bindings.identities):
        where = f"identities/{index}/credential"
        if identity.credential is not None and identity.credential.startswith("vault:"):
            # Not an endpoint's: the store is not asked for it (ADR 0027).
            problems.append(Problem(BINDINGS_FILE, where, GIVEN_AWAY))
        elif identity.credential is not None:
            check(BINDINGS_FILE, where, identity.credential)

    for index, account in enumerate(snapshot.bindings.accounts):
        where = f"accounts/{index}/home"
        if account.home is None:
            continue
        try:
            status = Path(account.home).stat()
        except OSError:
            problems.append(Problem(BINDINGS_FILE, where, "the login's home does not exist"))
            continue
        if not stat.S_ISDIR(status.st_mode):
            problems.append(Problem(BINDINGS_FILE, where, "the login's home is not a directory"))
        elif status.st_uid != os.geteuid():
            problems.append(
                Problem(BINDINGS_FILE, where, "the login's home belongs to another user")
            )
    return problems
