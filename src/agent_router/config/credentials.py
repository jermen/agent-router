"""Credential references, resolved at the moment of use and nowhere else.

Configuration holds references, never values. A value is read here, handed to
the one caller that needs it, and is not stored, logged or put in a message.
A native login is not a value the router can hold at all: it stays inside the
vendor's own client, and asking this module for it is an error by design.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Mapping
from pathlib import Path

from .documents import Problem, close, read_descriptor
from .snapshot import BINDINGS_FILE, REGISTRY_FILE, Snapshot

#: Looks up a reference of one scheme (``vault``, ``keyring``) in the installation's store.
Provider = Callable[[str], str]

_MAX_SECRET_BYTES = 16 * 1024


class CredentialError(Exception):
    """A reference that cannot be resolved here. The message never contains a value."""


class Secret:
    """A resolved value that does not show itself by accident."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(<hidden>)"

    __str__ = __repr__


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


def resolve(
    reference: str,
    *,
    environ: Mapping[str, str] | None = None,
    providers: Mapping[str, Provider] | None = None,
) -> Secret:
    """The value behind a reference. Raises ``CredentialError``."""
    scheme, _, rest = reference.partition(":")
    if scheme == "native":
        raise CredentialError("a native login stays inside its runtime; the router never reads it")
    if scheme == "env":
        value = (os.environ if environ is None else environ).get(rest, "")
    elif scheme == "file":
        value = _from_file(rest)
    elif scheme in (providers or {}):
        try:
            value = (providers or {})[scheme](rest)
        except Exception:
            raise CredentialError(f"the '{scheme}' store did not return the credential") from None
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

    def check(document: str, where: str, reference: str) -> None:
        try:
            resolve(reference, environ=environ, providers=providers)
        except CredentialError as error:
            problems.append(Problem(document, where, str(error)))

    unusable = snapshot.unusable()
    for index, entry in enumerate(snapshot.registry.models):
        if entry.enabled and entry.id not in unusable and entry.auth.mode == "api_key":
            check(REGISTRY_FILE, f"models/{index}/auth/credential", entry.auth.credential)
    for index, endpoint in enumerate(snapshot.bindings.endpoints):
        if endpoint.credential is not None:
            check(BINDINGS_FILE, f"endpoints/{index}/credential", endpoint.credential)
    for index, identity in enumerate(snapshot.bindings.identities):
        if identity.credential is not None:
            check(BINDINGS_FILE, f"identities/{index}/credential", identity.credential)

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
