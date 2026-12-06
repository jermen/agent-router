"""The filesystem boundary of a child client: what it can see of this machine (ADR 0006, 0017).

A client is started inside bubblewrap with a file system of its own. It sees
the system's programs and settings read-only (``/usr``, ``/etc`` and what
links there), its own program, the directory it works in (a writer's
worktree read-write, a reader's snapshot read-only), the run's private
directory, and the home of the login it runs as, and nothing else of the
machine: no other run's directory, no state directory, no configuration of
the router, no home of the person and no other login. ``/tmp`` is empty and
its own. The network is the machine's: a client talks to its model's API and
to the endpoints the run was given (ADR 0012 decides which): an endpoint
over HTTP is reached as outside, a stdio server is started inside and sees
what the client sees, its own program besides (``wrap``'s ``also``).

What the boundary is for, and what it is not: it keeps what the client can
read and write to the run's own places whatever the client does or is told
to do. Inside it, the client's own rules keep its model to the working
directory (ADR 0014). The login's files are inside, because the client needs
them, and its rules are what keep a model's tools out of them.

Only Claude Code is started this way. Codex's own sandbox is bubblewrap too,
and a bubblewrap inside another one is refused on a system that restricts
unprivileged user namespaces (Ubuntu's ``bwrap-userns-restrict``), so a Codex
child's commands are kept by its own sandbox, under the profile the adapter
asks for before every run (``codex.profile``).
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

#: The program, where distributions install it. Never looked up on a ``PATH``.
BUBBLEWRAP = Path("/usr/bin/bwrap")
#: Top-level names that are links into ``/usr`` on a merged system, or directories elsewhere.
_SYSTEM = ("bin", "sbin", "lib", "lib32", "lib64", "libx32")
#: Where a system that resolves names locally keeps the file ``/etc/resolv.conf`` links to.
_RESOLVER = Path("/run/systemd/resolve")


class SandboxError(Exception):
    """The boundary cannot be made. Nothing is started without it."""


@dataclass(frozen=True)
class Place:
    """A directory or file of the machine the child sees, at the same path."""

    path: Path
    writable: bool = False


@dataclass(frozen=True)
class Sandbox:
    """bubblewrap, and how it is asked to start a client."""

    program: Path = BUBBLEWRAP

    def system(self) -> list[str]:
        """The read-only system: programs, libraries, settings, and the resolver's file."""
        given = ["--ro-bind", "/usr", "/usr"]
        for name in _SYSTEM:
            path = Path("/") / name
            if path.is_symlink():
                given += ["--symlink", os.readlink(path), str(path)]
            elif path.is_dir():
                given += ["--ro-bind", str(path), str(path)]
        given += ["--ro-bind", "/etc", "/etc"]
        if _RESOLVER.is_dir():
            given += ["--ro-bind", str(_RESOLVER), str(_RESOLVER)]
        return given

    def arguments(
        self, places: Sequence[Place], directory: Path, *, network: bool = True
    ) -> list[str]:
        """Everything bubblewrap is told, up to the program it starts.

        ``network``: the machine's network, or none at all (a loopback of its own).
        """
        given = [
            str(self.program),
            "--unshare-user",
            "--unshare-pid",
            "--unshare-ipc",
            "--unshare-uts",
            "--unshare-cgroup-try",
            *(() if network else ("--unshare-net",)),
            "--die-with-parent",
            "--new-session",
            *self.system(),
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
        ]
        for place in places:
            resolved = place.path.resolve(strict=True)
            if not resolved.is_absolute() or resolved == Path("/"):
                raise SandboxError("a place of a child is a path below the root")
            given += ["--bind" if place.writable else "--ro-bind", str(resolved), str(resolved)]
        given += ["--chdir", str(directory.resolve(strict=True)), "--"]
        return given

    def wrap(
        self,
        command: Sequence[str],
        *,
        workdir: Path,
        writable: bool,
        private: Path,
        home: Path | None,
        also: Sequence[Path] = (),
        network: bool = True,
    ) -> list[str]:
        """A client's command line, started inside the boundary.

        ``command[0]`` is the client's program, which is shown to it read-only
        at its real path, links resolved, and started by that path. ``also``
        are files it is shown read-only besides: the program of a stdio MCP
        server named by its whole path, a certificate file the machine's
        settings name. ``network=False``: no network at all, the router's
        own checks (``agent_router.validation``).
        """
        if not command:
            raise SandboxError("there is no program to start")
        if not os.access(self.program, os.X_OK):
            raise SandboxError(f"bubblewrap is not installed at {self.program}")
        try:
            program = Path(command[0]).resolve(strict=True)
            places = [
                Place(program),
                Place(workdir, writable=writable),
                Place(private, writable=True),
            ]
            if home is not None:
                places.append(Place(home, writable=True))
            places += [Place(path) for path in also]
            return [*self.arguments(places, workdir, network=network), str(program), *command[1:]]
        except OSError as error:
            raise SandboxError(f"a place of the child is not there ({error.strerror})") from None

    def ready(self, scratch: Path) -> str | None:
        """Whether a child can be started inside the boundary here. Returns why not, if not."""
        if not os.access(self.program, os.X_OK):
            return f"bubblewrap is not installed at {self.program}"
        try:
            scratch.mkdir(parents=True, exist_ok=True, mode=0o700)
            command = [*self.arguments([Place(scratch, writable=True)], scratch), "/bin/true"]
            done = subprocess.run(  # noqa: S603 - fixed program, an argument vector
                command,
                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
                capture_output=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired, SandboxError) as error:
            return f"bubblewrap did not start ({type(error).__name__})"
        if done.returncode != 0:
            said = done.stderr.decode("utf-8", "replace").strip().splitlines()
            return f"bubblewrap cannot make a sandbox here ({(said or ['no reason'])[-1][:200]})"
        return None
