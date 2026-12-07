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

import contextlib
import os
import stat
import subprocess
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

#: The program, where distributions install it. Never looked up on a ``PATH``.
BUBBLEWRAP = Path("/usr/bin/bwrap")
#: Top-level names that are links into ``/usr`` on a merged system, or directories elsewhere.
_SYSTEM = ("bin", "sbin", "lib", "lib32", "lib64", "libx32")
#: Where a system that resolves names locally keeps the file ``/etc/resolv.conf`` links to.
_RESOLVER = Path("/run/systemd/resolve")


def exposed() -> tuple[Path, ...]:
    """Every directory of the machine a sandbox shows each child it starts, read-only, at
    its own path (``Sandbox.system``). A file of the router's own that lies in one is
    hidden from every child (``Sandbox.hidden``)."""
    return (Path("/usr"), *(Path("/") / name for name in _SYSTEM), Path("/etc"), _RESOLVER)


def _nothing() -> Iterable[Path]:
    return ()


def _mask(path: Path) -> list[str]:
    """What puts an empty directory, or ``/dev/null`` (which the box lets no child open:
    it is bound without devices), in a path's place."""
    if path.is_dir() and not path.is_symlink():
        return ["--tmpfs", str(path)]
    if path.exists() or path.is_symlink():
        return ["--ro-bind", "/dev/null", str(path)]
    return []


class SandboxError(Exception):
    """The boundary cannot be made. Nothing is started without it."""


@dataclass(frozen=True)
class Place:
    """A directory or file of the machine the child sees, at the same path."""

    path: Path
    writable: bool = False
    #: Shown besides the child's own places (its program, a server's, the Python the relay
    #: needs): never one of the router's own (``Sandbox.masks``).
    auxiliary: bool = False


@dataclass(frozen=True)
class Sandbox:
    """bubblewrap, and how it is asked to start a client."""

    program: Path = BUBBLEWRAP
    #: The router's own files and directories, links resolved, asked anew for every child:
    #: those it would see, in the system (``exposed``) or in a place it is given, are hidden
    #: from it (``/dev/null``, an empty directory in their place).
    hidden: Callable[[], Iterable[Path]] = _nothing

    def masks(
        self,
        given: Sequence[Path] = (),
        own: Path | None = None,
        auxiliary: Collection[Path] = (),
    ) -> tuple[list[str], list[str]]:
        """What hides the router's own files (``hidden``) wherever the child would see one:
        in the system, or in a place it is given (``given``, real paths). Two lists: what
        goes before the places are bound, for a hidden directory of the system a place lies
        in (the place is bound over it, the rest of it stays hidden), and what goes after
        them, for everything else, so that no bind uncovers it again. A place given is the
        child's, and so is what lies in its own home (``own``: its login, which only it
        uses). Raises ``SandboxError`` for a hidden directory that a place lies in and that
        lies in another place: one of the two would uncover what the other hides, for a
        file of the router's own that has another name (a hard link), which no mask covers,
        and for a place shown besides the child's own (``auxiliary``, among ``given``) that
        is one of the router's or lies in one, outside the child's home: no place of a
        child is, and that one is no child's. A mask of what lies in it would hide only
        what is known; the router's directory holds more."""
        system = [place.resolve() for place in exposed()]
        before: list[str] = []
        after: list[str] = []
        for path in self.hidden():
            mine = own is not None and path.is_relative_to(own)
            if path in auxiliary or (
                not mine and any(place.is_relative_to(path) for place in auxiliary)
            ):
                raise SandboxError(
                    "a place shown to the child besides its own is, or lies in, one of the router's"
                )
            seen = any(path.is_relative_to(place) for place in system)
            inside = any(path.is_relative_to(place) for place in given)
            if not seen and (
                not inside or path in given or (own is not None and path.is_relative_to(own))
            ):
                # Neither in the system nor in a place given that is not the child's own:
                # the child does not see it, and it has nothing to hide.
                continue
            with contextlib.suppress(OSError):
                status = path.lstat()
                if stat.S_ISREG(status.st_mode) and status.st_nlink > 1:
                    # A mask covers a name; the file has others, which the child may see.
                    raise SandboxError("a file of the router's own has more than one name")
            if path in given or (own is not None and path.is_relative_to(own)):
                continue
            if any(place.is_relative_to(path) for place in given):
                if inside:
                    raise SandboxError("a place of the child lies in a place of the router's")
                if seen:
                    before += _mask(path)
            elif seen or inside:
                after += _mask(path)
        return before, after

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
        self,
        places: Sequence[Place],
        directory: Path,
        *,
        network: bool = True,
        own: Path | None = None,
    ) -> list[str]:
        """Everything bubblewrap is told, up to the program it starts.

        ``network``: the machine's network, or none at all (a loopback of its own).
        ``own``: the child's home, its login's, where nothing is hidden (``masks``).
        """
        bound = []
        for place in places:
            resolved = place.path.resolve(strict=True)
            if not resolved.is_absolute() or resolved == Path("/"):
                raise SandboxError("a place of a child is a path below the root")
            bound.append((place, resolved))
        before, after = self.masks(
            [resolved for _, resolved in bound],
            None if own is None else own.resolve(),
            {resolved for place, resolved in bound if place.auxiliary},
        )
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
            *before,
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
        ]
        for place, resolved in bound:
            given += ["--bind" if place.writable else "--ro-bind", str(resolved), str(resolved)]
        given += [*after, "--chdir", str(directory.resolve(strict=True)), "--"]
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
        relay: Path | None = None,
        network: bool = True,
    ) -> list[str]:
        """A client's command line, started inside the boundary.

        ``command[0]`` is the client's program, which is shown to it read-only
        at its real path, links resolved, and started by that path. ``also``
        are files it is shown read-only besides: the program of a stdio MCP
        server named by its whole path, a certificate file the machine's
        settings name. ``relay``: the directory the dispatch's tools are
        served from (ADR 0026), which its desk made among the router's places:
        the dispatch's own, shown read-only like its other places, and the one
        place of the router's a child is shown. ``network=False``: no network
        at all, the router's own checks (``agent_router.validation``).
        """
        if not command:
            raise SandboxError("there is no program to start")
        if not os.access(self.program, os.X_OK):
            raise SandboxError(f"bubblewrap is not installed at {self.program}")
        try:
            program = Path(command[0]).resolve(strict=True)
            places = [
                Place(program, auxiliary=True),
                Place(workdir, writable=writable),
                Place(private, writable=True),
            ]
            if home is not None:
                places.append(Place(home, writable=True))
            if relay is not None:
                places.append(Place(relay))
            places += [Place(path, auxiliary=True) for path in also]
            given = self.arguments(places, workdir, network=network, own=home)
            return [*given, str(program), *command[1:]]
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
