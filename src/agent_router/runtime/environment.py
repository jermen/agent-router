"""The environment and the private directory of one child client.

A child is given an environment that is made for it, and nothing of the
router's own: not the person's home, not a token of another tool, not a
variable that points a client at somebody else's endpoint. The few things
taken over from the router's process are named here, one by one.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import stat
from collections.abc import Callable, Iterable, Iterator, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..client.hook import CHILD_ENV
from ..config.credentials import Secret

#: Where a child finds programs. Not the person's ``PATH``: a directory of theirs before
#: ``/usr/bin`` would decide what a child's ``git`` is.
PATH = "/usr/local/bin:/usr/bin:/bin"

#: The only variables taken over from the router's own environment: how this machine
#: reaches the network, and which certificate authorities it trusts. Neither says where a
#: client's API is.
INHERITED = (
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
    "ALL_PROXY",
    "https_proxy",
    "http_proxy",
    "no_proxy",
    "all_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS",
)

#: Of those, the ones that name a proxy. A proxy's user or password is not handed on.
PROXIES = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy")

#: What a transcript holds in place of a line whose secrets could not be taken out.
UNKEPT = "[agent-router] A line that is not JSON is not kept: the run holds credentials."
#: What a transcript holds in place of a line that is not text, of a run that holds none.
UNREADABLE = "[agent-router] A line that is not text of UTF-8 is not kept."
#: The shortest credential a child is given. What it wrote is searched for each one, and a
#: shorter one is in every text by chance: it could not be taken out, so it is not given.
SHORTEST = 8
REDACTED = "[redacted]"


class NotPrivate(Exception):
    """A directory for a run that is not this user's alone."""


def private(directory: Path) -> Path:
    """Make a run's directory with what a child needs in it, or raise ``NotPrivate``.

    The directory is the caller's: one per invocation, empty, and of nobody
    else. A child's ``HOME`` and its temporary files are in it, so that what a
    client writes "at home" is the run's and is gone with it. A directory that
    holds anything already is not taken: what is in it is another
    invocation's (one whose end was not known keeps its files), and neither
    this invocation's to use nor to remove.
    """
    try:
        directory.mkdir(mode=0o700, parents=False, exist_ok=True)
        found = directory.lstat()
    except OSError as error:
        raise NotPrivate(f"the run's directory cannot be made: {error.strerror}") from None
    if (
        not stat.S_ISDIR(found.st_mode)
        or found.st_uid != os.geteuid()
        or stat.S_IMODE(found.st_mode) & 0o077
    ):
        raise NotPrivate("the run's directory is a directory of this user alone (mode 700)")
    try:
        holds = any(directory.iterdir())
    except OSError as error:
        raise NotPrivate(f"the run's directory cannot be read: {error.strerror}") from None
    if holds:
        raise NotPrivate("the run's directory holds something already: each invocation has its own")
    made: list[Path] = []
    try:
        for name in ("home", "tmp"):
            path = directory / name
            path.mkdir(mode=0o700)
            made.append(path)
    except OSError as error:
        # Nothing of a directory that could not be made whole is left behind.
        for path in reversed(made):
            with contextlib.suppress(OSError):
                path.rmdir()
        raise NotPrivate(f"the run's directory cannot be made: {error.strerror}") from None
    return directory


def written(path: Path, text: str) -> Path:
    """Write a file of the run for its owner alone: a prompt, a configuration.

    A file that could not be written whole is not left behind.
    """
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(text)
    except BaseException:
        with contextlib.suppress(OSError):
            path.unlink()
        raise
    return path


def _signed(proxy: str) -> bool:
    """Whether a proxy's address carries a user or a password (or cannot be read)."""
    try:
        parts = urlsplit(proxy if "://" in proxy else "//" + proxy)
        return parts.username is not None or parts.password is not None
    except ValueError:
        return True


def unsupported(inherited: Mapping[str, str] | None = None) -> str | None:
    """Why the router's environment is not handed to a child, if it is not.

    A proxy that wants a user and a password is not supported: the password
    would be in the client's environment and in what it says of its
    connections, and is not a secret of the run that anything takes out. A
    child goes through a proxy that needs none from it (one on this machine
    that signs in for it, say), or through none.
    """
    source = os.environ if inherited is None else inherited
    signed = [name for name in PROXIES if source.get(name) and _signed(source[name])]
    if signed:
        return (
            f"{', '.join(signed)} names a user or password: a child is not given a proxy "
            "that signs in with one"
        )
    return None


def too_short(secrets: Iterable[Secret]) -> bool:
    """Whether a credential is too short to be taken out of what a client writes."""
    return any(len(secret.reveal()) < SHORTEST for secret in secrets)


def child(
    directory: Path,
    own: Mapping[str, str],
    secrets: Mapping[str, Secret] | None = None,
    inherited: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The whole environment of a child: what every child has, the client's own, the secrets.

    ``own`` is what the adapter sets for its client (where its login is).
    ``secrets`` are values for this one process: an API key, the credential
    of an endpoint the run was given. ``inherited`` is the router's own
    environment, of which only ``INHERITED`` is read, and never a proxy that
    signs in (``unsupported``).
    """
    source = os.environ if inherited is None else inherited
    environment = {
        name: source[name]
        for name in INHERITED
        if source.get(name) and not (name in PROXIES and _signed(source[name]))
    }
    environment.update(
        {
            "PATH": PATH,
            "HOME": str(directory / "home"),
            "TMPDIR": str(directory / "tmp"),
            "LANG": "C.UTF-8",
            "TERM": "dumb",
            "NO_COLOR": "1",
        }
    )
    environment.update(own)
    environment.update({name: value.reveal() for name, value in (secrets or {}).items()})
    # Last, so that nothing above can take it away: a child is a child.
    environment[CHILD_ENV] = "1"
    return environment


class Scrub:
    """Take the run's secrets out of whatever a client wrote, before anybody keeps it.

    A client is not known to print its credentials. A tool's output, an error
    of a server or an echo of the environment can hold one all the same, and
    what a run leaves (an answer, a transcript, an error message, progress)
    is read by models and kept in logs.

    A client writes JSON, in which a value can be spelt with escapes. A line
    of JSON is decoded first and every value of it searched (``line``), so
    that what is read from a line is clean whatever its spelling, and what is
    kept of it is written again from the clean values. Text that is not JSON
    (a damaged line, the client's standard error) can spell a secret in ways
    no search knows of: of a run that holds secrets it is not kept at all
    (``line``, ``diagnostic``). A secret shorter than ``SHORTEST`` is taken
    out too, and is never given (``too_short``).
    """

    def __init__(self, secrets: Iterable[Secret]) -> None:
        values = {secret.reveal() for secret in secrets} - {""}
        spelt = set(values)
        for value in values:
            for ascii_only in (True, False):
                escaped = json.dumps(value, ensure_ascii=ascii_only)[1:-1]
                spelt |= {escaped, escaped.replace("/", "\\/")}
        self._values = sorted(spelt, key=len, reverse=True)

    @property
    def holds(self) -> bool:
        """Whether there is anything to take out: the run was given a secret."""
        return bool(self._values)

    def __call__(self, text: str) -> str:
        for value in self._values:
            text = text.replace(value, REDACTED)
        return text

    def value(self, item: Any) -> Any:
        """A decoded JSON value with the secrets taken out of every value, keys too.

        A number is a secret's spelling too when the secret is digits.
        """
        if isinstance(item, str):
            return self(item)
        if isinstance(item, list):
            return [self.value(one) for one in item]
        if isinstance(item, dict):
            return {self(str(key)): self.value(one) for key, one in item.items()}
        if isinstance(item, int | float | Decimal) and not isinstance(item, bool):
            spelt = str(item) if isinstance(item, Decimal) else json.dumps(item)
            return REDACTED if self(spelt) != spelt else item
        return item

    def line(self, text: str) -> tuple[str, Any]:
        """A line as it is kept, and the JSON value it holds, both clean.

        The value is ``None`` when the line is not JSON. A number with a
        fraction or an exponent is read as the decimal it spells
        (``Decimal``), not as the nearest binary fraction. Of a run that holds
        secrets, a line of JSON is kept as its clean value written again, and
        a line that is not JSON is not kept (``UNKEPT``).
        """
        try:
            found = json.loads(text, parse_float=Decimal)
            clean = self.value(found)
        except (ValueError, RecursionError):
            return (UNKEPT if self.holds and text.strip() else text), None
        if not self.holds:
            return text, clean
        return self(_written(clean)), clean

    def read(self, raw: bytes) -> tuple[str, Any]:
        """A line of a client's output as it is kept, and the JSON value it holds (``line``).

        A line that is not whole text is damage, and holds no value (``None``):
        bytes that are not UTF-8, and JSON that spells half of a surrogate
        pair, which no character of UTF-8 is. Neither is kept as it came.
        """
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return (UNKEPT if self.holds else UNREADABLE), None
        kept, found = self.line(text)
        try:
            _written(found).encode("utf-8")
        except UnicodeEncodeError:
            return (UNKEPT if self.holds else UNREADABLE), None
        return kept, found

    def diagnostic(self, text: str) -> str | None:
        """A client's own words that are not JSON (its standard error), if they may be kept.

        ``None`` for a run that holds secrets: whether such text spells one
        cannot be known.
        """
        return None if self.holds else text


def _number(item: object) -> float:
    """A decimal a line was read with, as JSON writes a number again."""
    if isinstance(item, Decimal):
        return float(item)
    raise TypeError(f"{type(item).__name__} is not a value of JSON")


def _written(value: Any) -> str:
    """A value of JSON written again, its characters as they are."""
    return json.dumps(value, ensure_ascii=False, default=_number)


class Started:
    """Whether every process an invocation started is known to have ended."""

    def __init__(self) -> None:
        self.all_ended = True

    def saw(self, all_ended: bool) -> None:
        self.all_ended &= all_ended


@contextlib.contextmanager
def clearing(directory: Path, made: Iterable[str], ended: Callable[[], bool]) -> Iterator[None]:
    """Remove what an invocation made in a run's directory when it is over, however it ends.

    By a return or by an exception: what it made is removed when everything
    it started is known to have ended (``ended``), and kept when that is not
    known: a process that may still be there may still read it.
    """
    try:
        yield
    finally:
        if ended():
            cleared(directory, made)


def cleared(directory: Path, made: Iterable[str]) -> None:
    """Remove what an adapter made in a run's directory for its client.

    Called once everything of the run has ended: a process that may still be
    there may still read them. What is not removed then (an end that is not
    known, or a file that resists) is left in the run's private directory,
    which is its caller's.
    """
    for name in made:
        path = directory / name
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
