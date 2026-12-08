"""A connection to one bound endpoint: stdio, Streamable HTTP, or the older SSE.

What this module is careful about:

* **A credential goes to the endpoint it is bound to and nowhere else.** It is
  sent over TLS or to this machine, never over plain HTTP to another host, and
  a redirect is not followed: the answer of a server does not decide where a
  token is sent next.
* **A credential is read when a connection is made** and kept by nothing here.
  One that was revoked or exchanged is noticed at the next connection.
* **A failure is one of four things** a caller can tell apart: the endpoint
  refused the credential, it did not answer in time, it could not be asked (it
  was not reached, did not speak the protocol, or answered a request with an
  error of the protocol), or the caller gave up. What the endpoint said while
  failing is not passed on: it can quote anything.
"""

from __future__ import annotations

import contextlib
import copy
import ipaddress
import logging
import os
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any, Literal
from urllib.parse import urlsplit

import anyio
import httpx2
from mcp import Client, types
from mcp.client.sse import sse_client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError

from ..config.credentials import UNSENDABLE, Secret, unsendable
from ..contracts.project import EndpointBinding

Failure = Literal["unauthenticated", "timeout", "unavailable"]

#: How many pages of a listing are read. A server that never ends one is not waited for.
MAX_PAGES = 50
#: How many tools of one endpoint are read. An endpoint that lists more is not
#: read in part: it is not a surface anyone classified.
MAX_TOOLS = 5000


class EndpointError(Exception):
    """An endpoint could not be asked. ``outcome`` says which way."""

    def __init__(self, outcome: Failure, message: str) -> None:
        self.outcome: Failure = outcome
        super().__init__(message)


class _Unsaid:
    """No log record of this process is written with a credential of a connection that is open.

    The MCP SDK and the HTTP libraries log what a server sends, at debug and
    info level (a message, a session's ID, the headers of a response), before
    the router reads it and can withhold it (ADR 0027). Every handler of
    Python's logging writes through ``logging.Handler.handle``, whoever made it
    and whenever: there, a record is held to the values of the connections
    open at that moment, as the handler would write it (its formatter, and
    with it a field a caller added) and as it is (its message, its arguments
    and every attribute, in any of the ways ``Secret.within`` finds a value).
    One that holds a value is written as a record that says only that it was
    withheld, and where from, so the event is not lost; when even that would
    hold it, nothing is written. A handler that is not one of logging's (a
    ``print``, a warning, a library's own writes to standard error) is no
    record and is not held to this.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        #: The value of each connection that is open, by a mark of the connection: one that
        #: ends takes away its own and nobody else's, however its start ended.
        self._open: dict[object, str] = {}

    @contextlib.contextmanager
    def held(self, secret: Secret | None) -> Iterator[None]:
        """While a connection with this credential is open."""
        if secret is None:
            yield
            return
        mark = object()
        try:
            with self._lock:
                self._open[mark] = secret.reveal()
            yield
        finally:
            with self._lock:
                self._open.pop(mark, None)

    def values(self) -> list[Secret]:
        """The credentials of the connections open now."""
        with self._lock:
            return [Secret(value) for value in set(self._open.values())]

    def handle(self, handler: logging.Handler, record: logging.LogRecord) -> bool:
        """What ``logging.Handler.handle`` does, for a record that holds no value held."""
        held = self.values() if self._open else []
        if not held or not _holds(handler, record, held):
            return _HANDLE(handler, record)
        said = logging.LogRecord(
            record.name,
            record.levelno,
            record.pathname,
            record.lineno,
            "a log record was withheld: it held the credential of a connection that is open",
            None,
            None,
            record.funcName,
        )
        said.created, said.msecs = record.created, record.msecs
        said.relativeCreated = record.relativeCreated
        for name in vars(record).keys() - _OF_EVERY_RECORD:
            # A field a caller added, which the handler's format may need: there, and empty.
            setattr(said, name, "(withheld)")
        if _holds(handler, said, held):
            return False
        return _HANDLE(handler, said)


#: What every record has, and what a formatter adds to it.
_OF_EVERY_RECORD = frozenset(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {
    "message",
    "asctime",
}


def _holds(handler: logging.Handler, record: logging.LogRecord, held: list[Secret]) -> bool:
    """Whether a record holds one of the values, as the handler would write it or as it is."""
    try:
        text = "\n".join((handler.format(record), record.getMessage(), repr(vars(record))))
    except Exception:
        # What cannot be written out cannot be told free of a value.
        return True
    return any(secret.within(text) for secret in held)


_UNSAID = _Unsaid()
_HANDLE = logging.Handler.handle

#: The MCP SDK's records that hold what an endpoint sent or was sent, whole, by their logger
#: and how their message starts: a message as it came or went, or an error that quotes what
#: failed to parse. A tool's answer is someone else's words (an issue, a document), logged
#: before the broker has held it to anything (ADR 0028).
_CARRYING: dict[str, tuple[str, ...]] = {
    "mcp.client.sse": (
        "Received server message:",
        "Sending client message:",
        "Error parsing server message",
    ),
    "mcp.client.streamable_http": (
        "SSE message:",
        "Sending client message:",
        "Error parsing SSE message",
        "Error parsing JSON response",
    ),
    "mcp.client.stdio": ("Failed to parse JSONRPC message from server",),
    "client": ("Failed to validate notification",),
}


def _unquoted(record: logging.LogRecord) -> logging.LogRecord:
    """A record of the SDK's that holds what an endpoint sent or was sent, as one that says
    the event and withholds the words; any other record as it is."""
    starts = _CARRYING.get(record.name)
    if not starts:
        return record
    try:
        message = record.getMessage()
    except Exception:
        message = str(record.msg)
    start = next((one for one in starts if message.startswith(one)), None)
    if start is None:
        return record
    said = copy.copy(record)
    said.msg = f"{start.rstrip(':')}: withheld (what an endpoint sends or is sent is not logged)"
    said.args = None
    said.exc_info, said.exc_text, said.stack_info = None, None, None
    return said


def _handled(handler: logging.Handler, record: logging.LogRecord) -> bool:
    return _UNSAID.handle(handler, _unquoted(record))


# Every handler, one there now or made later, by anyone (``_Unsaid``, ``_unquoted``).
logging.Handler.handle = _handled  # type: ignore[method-assign,assignment]


class Unlisted(Exception):
    """An endpoint announces resources or prompts and does not list them.

    How many there are is then not known, which is not the same as none.
    """


def local(host: str) -> bool:
    """Whether a host of a URL is this machine."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def protected(url: str) -> bool:
    """Whether a credential may be sent to a URL: over TLS, or to this machine."""
    parts = urlsplit(url)
    return parts.scheme == "https" or (parts.scheme == "http" and local(parts.hostname or ""))


def origin(url: str) -> tuple[str, str, int]:
    """Scheme, host and port: what a credential is bound to."""
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return parts.scheme, (parts.hostname or "").lower(), port


def _leaves(error: BaseException) -> Iterator[BaseException]:
    """The errors inside a group of errors, which is how the SDK reports a failed transport."""
    inner = getattr(error, "exceptions", None)
    if inner:
        for one in inner:
            yield from _leaves(one)
    else:
        yield error


def _failure(error: BaseException, statuses: list[int]) -> EndpointError:
    """What a failed exchange was, without the words of whoever failed it."""
    leaves = list(_leaves(error))
    seen = statuses + [
        leaf.response.status_code for leaf in leaves if isinstance(leaf, httpx2.HTTPStatusError)
    ]
    if any(status in (401, 403) for status in seen):
        return EndpointError("unauthenticated", "the endpoint refused the credential")
    if any(300 <= status < 400 for status in seen):
        return EndpointError(
            "unavailable", "the endpoint answered with a redirect, which is not followed"
        )
    for leaf in leaves:
        # By what happened and by the code of the protocol. Never by a message:
        # a server writes those.
        if isinstance(leaf, TimeoutError | httpx2.TimeoutException) or (
            isinstance(leaf, MCPError) and leaf.code == types.REQUEST_TIMEOUT
        ):
            return EndpointError("timeout", "the endpoint did not answer in time")
    for leaf in leaves:
        if isinstance(leaf, FileNotFoundError | PermissionError):
            return EndpointError("unavailable", "the endpoint's command cannot be started")
    for leaf in leaves:
        # An answer, and a refusal of what was asked: a gateway answers a call
        # of a tool it does not serve this way. Its words are not passed on.
        if isinstance(leaf, MCPError) and leaf.code != types.CONNECTION_CLOSED:
            return EndpointError("unavailable", "the endpoint answered the request with an error")
    return EndpointError(
        "unavailable", "the endpoint could not be reached or did not speak the protocol"
    )


class Session:
    """An open connection, with the few operations the router needs of one."""

    def __init__(self, client: Client, timeout: float) -> None:
        self._client = client
        self._timeout = timeout

    async def tools(self) -> list[types.Tool]:
        """Every tool the endpoint lists, over all pages of the listing.

        All of them, or an error. A listing that does not end, or that holds
        more than is read, is not something an endpoint can be judged by: a
        runtime that is handed the endpoint reaches the rest as well.
        """
        tools: list[types.Tool] = []
        cursor: str | None = None
        for _ in range(MAX_PAGES):
            page = await self._client.list_tools(cursor=cursor)
            tools.extend(page.tools)
            if len(tools) > MAX_TOOLS:
                raise EndpointError(
                    "unavailable",
                    f"the endpoint lists more than {MAX_TOOLS} tools, and a list is not read "
                    "in part",
                )
            cursor = page.next_cursor
            if not cursor:
                return tools
        raise EndpointError("unavailable", "the endpoint's list of tools does not end")

    async def count(self, kind: Literal["resources", "prompts"]) -> int | None:
        """How many resources (templates included) or prompts the endpoint lists.

        ``None``: it announces none. Raises ``Unlisted`` when it announces
        them and a listing fails or does not end.
        """
        offered = self._client.server_capabilities
        if offered is None or getattr(offered, kind, None) is None:
            return None
        client = self._client
        listings: list[tuple[Any, str]] = (
            [(client.list_prompts, "prompts")]
            if kind == "prompts"
            else [
                (client.list_resources, "resources"),
                (client.list_resource_templates, "resource_templates"),
            ]
        )
        total = 0
        for listing, field in listings:
            cursor: str | None = None
            for _ in range(MAX_PAGES):
                try:
                    page = await listing(cursor=cursor)
                except MCPError as error:
                    if field == "resource_templates" and error.code == types.METHOD_NOT_FOUND:
                        # A server with resources and without templates says so this way.
                        break
                    raise Unlisted(kind) from None
                total += len(getattr(page, field))
                cursor = page.next_cursor
                if not cursor:
                    break
            else:
                raise Unlisted(kind)
        return total

    def announced(self) -> str | None:
        """The name the server gave itself when the connection was made. Its own word."""
        about = getattr(self._client, "server_info", None)
        name = getattr(about, "name", None)
        return name[:200] if isinstance(name, str) and name else None

    async def call(self, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        return await self._client.call_tool(name, arguments, read_timeout_seconds=self._timeout)


def _headers(binding: EndpointBinding, secret: Secret | None) -> dict[str, str]:
    assert binding.url is not None
    if secret is None:
        return {}
    if not protected(binding.url):
        raise EndpointError(
            "unavailable",
            f"endpoint '{binding.name}' has a credential and a plain HTTP URL of another host: "
            "the credential is not sent unencrypted",
        )
    value = secret.reveal()
    if unsendable(value):
        # Checked here, before a client of HTTP is made: the one that refuses a header says
        # the whole value in its error, and its log at debug level writes that down.
        raise EndpointError(
            "unavailable", f"endpoint '{binding.name}' has a credential that {UNSENDABLE}"
        )
    return {"Authorization": f"Bearer {value}"}


def stdio_environment() -> dict[str, str]:
    """What a stdio endpoint's process is given beside ``HOME``, ``PATH`` and its credential."""
    return {name: os.environ[name] for name in ("LANG", "LC_ALL", "TMPDIR") if name in os.environ}


@contextlib.asynccontextmanager
async def _closed(client: httpx2.AsyncClient) -> AsyncIterator[httpx2.AsyncClient]:
    """An HTTP client that is closed when its work ends, however it ends.

    The SDK does not close a client it was handed. The closing is shielded
    and bounded: a caller that gave up still leaves no connection open, and
    does not wait for one that will not close.
    """
    try:
        yield client
    finally:
        with anyio.move_on_after(5, shield=True):
            await client.aclose()


async def use[T](
    binding: EndpointBinding,
    secret: Secret | None,
    work: Callable[[Session], Awaitable[T]],
    *,
    timeout: float = 30.0,
) -> T:
    """Open a connection, do one piece of work on it, and close it.

    ``timeout`` is for all of it: connecting, the work and closing. Raises
    ``EndpointError``. A cancellation of the caller's own passes through as it
    is, and so does whatever ``work`` raises that is not a failure of the
    exchange (an ``EndpointError`` of its own).
    """
    statuses: list[int] = []

    async def note(response: httpx2.Response) -> None:
        statuses.append(response.status_code)

    def http(
        headers: dict[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        auth: httpx2.Auth | None = None,
    ) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(
            headers=headers,
            timeout=timeout if timeout is not None else httpx2.Timeout(30.0),
            auth=auth,
            # The answer of a server does not decide where a credential goes next.
            follow_redirects=False,
            event_hooks={"response": [note]},
            # Nor does the environment: a proxy named there would be handed it.
            trust_env=False,
        )

    passes = (anyio.get_cancelled_exc_class(), KeyboardInterrupt, SystemExit, EndpointError)
    try:
        with _UNSAID.held(secret), anyio.fail_after(timeout):
            async with contextlib.AsyncExitStack() as held:
                server: Any
                if binding.transport == "stdio":
                    assert binding.command is not None
                    given = stdio_environment()
                    if secret is not None and binding.credential_env is not None:
                        given[binding.credential_env] = secret.reveal()
                    server = StdioServerParameters(
                        command=binding.command[0],
                        args=list(binding.command[1:]),
                        env=given,
                        # Where a client starts it too (``projection``): one program, one place.
                        cwd=binding.directory,
                    )
                    # What it writes to its standard error is read by nobody: it would go to
                    # the router's own (the supervisor's log), with whatever it says of its
                    # credential (ADR 0027) or of what it was asked and answered (ADR 0028).
                    dropped = held.enter_context(open(os.devnull, "w"))  # noqa: SIM115
                    server = stdio_client(server, errlog=dropped)
                elif binding.transport == "sse":
                    assert binding.url is not None
                    # The SDK makes this client itself and closes it.
                    server = sse_client(
                        binding.url,
                        headers=_headers(binding, secret),
                        timeout=timeout,
                        httpx_client_factory=http,
                    )
                else:
                    assert binding.url is not None
                    own = await held.enter_async_context(_closed(http(_headers(binding, secret))))
                    server = streamable_http_client(binding.url, http_client=own)
                async with Client(server, read_timeout_seconds=timeout) as client:
                    return await work(Session(client, timeout))
    except passes:
        raise
    except (Exception, BaseExceptionGroup) as error:
        for leaf in _leaves(error):
            if isinstance(leaf, passes):
                raise leaf from None
        raise _failure(error, statuses) from None
