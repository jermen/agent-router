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
import ipaddress
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any, Literal
from urllib.parse import urlsplit

import anyio
import httpx2
from mcp import Client, types
from mcp.client.sse import sse_client
from mcp.client.stdio import StdioServerParameters
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError

from ..config.credentials import Secret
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
    return {"Authorization": f"Bearer {secret.reveal()}"}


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
        with anyio.fail_after(timeout):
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
