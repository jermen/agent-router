"""The run's tools as a child's client starts them: a pipe to the dispatch's broker (ADR 0026).

A child's MCP client starts this as a stdio server. It passes what the client
writes to the socket of the dispatch (``desk.SOCKET``) in the directory it is
named, and what comes back to the client, until either side ends. It decides
nothing, holds no credential and reads no other file: the router's broker on
the other end of the socket answers every request.

It is copied into the dispatch's private directory and started there with
``-I -S``, with the standard library alone: a client starts it inside the
run's box, which shows the system, the Python installation and that
directory, and in a directory of the person's, where nothing is read from.
It changes into the socket's directory before it connects, so that the
socket is named by a short path whatever the directory's length.
"""

from __future__ import annotations

import contextlib
import os
import socket
import sys
import threading

CHUNK = 1 << 16


def _forward(link: socket.socket) -> None:
    """What the client writes, to the broker. Its end is the end of what is sent."""
    given = sys.stdin.fileno()
    with contextlib.suppress(OSError):
        while True:
            data = os.read(given, CHUNK)
            if not data:
                break
            link.sendall(data)
    with contextlib.suppress(OSError):
        link.shutdown(socket.SHUT_WR)


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        sys.stderr.write("usage: relay <directory> <socket>\n")
        return 2
    directory, name = argv[1], argv[2]
    link = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        os.chdir(directory)
        link.connect(name)
    except OSError as error:
        sys.stderr.write(f"the run's tools cannot be reached: {error.strerror}\n")
        return 1
    threading.Thread(target=_forward, args=(link,), daemon=True).start()
    out = sys.stdout.buffer
    try:
        while True:
            data = link.recv(CHUNK)
            if not data:
                break
            out.write(data)
            out.flush()
    except OSError:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
