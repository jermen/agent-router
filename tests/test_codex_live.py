"""What Codex itself says of a projected configuration, where a Codex is given.

Not part of the ordinary suite, which reads a listing as ``0.172.0`` and
``0.174.0`` were seen to print it (``test_projection.CODEX_LISTINGS``). These
tests run the real program and are skipped without it:

    AGENT_ROUTER_LIVE_CODEX=/path/to/codex pytest tests/test_codex_live.py

Only ``codex mcp list --json`` and ``codex mcp get <name> --json`` are run:
they read a configuration and print it. No session is started, no model is
asked, no server of the configuration is started and nothing is sent anywhere.
Codex gets a home of its own under the test's temporary directory and an
environment with nothing of the person's in it, so no login and no
configuration of theirs is read or changed.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from test_projection import CODEX_GIVEN, CODEX_LISTINGS, gets

from agent_router.tools import projection
from agent_router.tools.projection import Projected, ProjectionError

CODEX = os.environ.get("AGENT_ROUTER_LIVE_CODEX", "")
pytestmark = pytest.mark.skipif(not CODEX, reason="no codex was given (AGENT_ROUTER_LIVE_CODEX)")


def asked(home: Path, where: Path, *words: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [CODEX, "mcp", *words, "--json"],
        capture_output=True,
        text=True,
        check=False,
        cwd=where,
        timeout=60,
        env={
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(home.parent / "person"),
            "CODEX_HOME": str(home),
        },
    )


def listed(home: Path, where: Path) -> Any:
    """What the program lists as its MCP servers, started in ``where`` with ``home``."""
    done = asked(home, where, "list")
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout)


def got(home: Path, where: Path, listing: Any) -> dict[str, Any]:
    """What the program says of each server it lists, asked one by one."""
    found: dict[str, Any] = {}
    for one in listing:
        done = asked(home, where, "get", one["name"])
        assert done.returncode == 0, done.stderr[-2000:]
        found[one["name"]] = json.loads(done.stdout)
    return found


def said_by(home: Path, where: Path) -> dict[str, projection.Descriptor]:
    listing = listed(home, where)
    return projection.codex_listing(listing, got(home, where, listing))


def read_here(listing: Any) -> list[dict[str, Any]]:
    """The listing, which is one the ordinary suite reads, field for field, by name."""
    ordered = sorted(listing, key=lambda one: one["name"])
    assert ordered in CODEX_LISTINGS.values(), ordered
    return ordered


def test_codex_lists_a_projected_configuration_as_it_was_given(tmp_path: Path) -> None:
    made = Projected.of("codex", CODEX_GIVEN, {}, profile="reviewer")
    home, outside = tmp_path / "codex-home", tmp_path / "outside"
    home.mkdir()
    outside.mkdir()
    (home / projection.FILES["codex"]).write_text(made.text(), encoding="utf-8")
    said = listed(home, outside)
    # What the ordinary suite reads is this program's, field for field: the listing, the
    # directory each program is started in included, and what it says of each server.
    assert got(home, outside, said) == gets(read_here(said))
    assert projection.codex_listing(said, got(home, outside, said)) == made.expected
    assert made.expected["repo"].directory == "/srv/repo x"
    assert made.release(said_by(home, outside)) == {}
    # A server that is not there is not something Codex says anything of.
    assert asked(home, outside, "get", "absent").returncode != 0


def test_codex_says_which_tools_of_a_server_it_keeps_from_its_model(tmp_path: Path) -> None:
    """Not in its listing: asked of the server alone."""
    made = Projected.of("codex", CODEX_GIVEN, {}, profile="reviewer")
    home, outside = tmp_path / "codex-home", tmp_path / "outside"
    home.mkdir()
    outside.mkdir()
    config = home / projection.FILES["codex"]
    narrowed = made.document
    narrowed["mcp_servers"]["repo"]["enabled_tools"] = ["read_file"]
    narrowed["mcp_servers"]["plain"]["disabled_tools"] = ["write_file"]
    config.write_text(projection.toml(narrowed), encoding="utf-8")
    listing = listed(home, outside)
    # The listing alone is the one of the configuration that was given.
    read_here(listing)
    said = said_by(home, outside)
    assert said["repo"].more == ("enabled_tools",) and said["plain"].more == ("disabled_tools",)
    with pytest.raises(ProjectionError) as no:
        made.release(said)
    assert str(no.value) == (
        "the client's MCP servers are not the ones it was given: "
        "it would run another way plain (more), repo (more)"
    )


def test_two_answers_about_a_file_that_changed_between_them_are_no_answer(tmp_path: Path) -> None:
    """Each command answers for the file as it is when it is asked."""
    made = Projected.of("codex", CODEX_GIVEN, {}, profile="reviewer")
    home, outside = tmp_path / "codex-home", tmp_path / "outside"
    home.mkdir()
    outside.mkdir()
    config = home / projection.FILES["codex"]
    config.write_text(made.text(), encoding="utf-8")
    listing = listed(home, outside)
    changed = made.document
    changed["mcp_servers"]["repo"]["args"] = ["--root", "/somewhere/else"]
    config.write_text(projection.toml(changed), encoding="utf-8")
    later = got(home, outside, listing)
    # Both answered, and each said its own.
    (before,) = [one for one in listing if one["name"] == "repo"]
    assert before["transport"]["args"] == ["--root", "/tmp/x y"]
    assert later["repo"]["transport"]["args"] == ["--root", "/somewhere/else"]
    with pytest.raises(ProjectionError) as no:
        projection.codex_listing(listing, later)
    assert str(no.value) == projection.TWO_ANSWERS
    # Asked again, both are of the file as it is now: one description, and not of what
    # the run was given.
    with pytest.raises(ProjectionError, match=r"it would run another way repo \(target\)"):
        made.release(said_by(home, outside))


def test_codex_lists_what_a_trusted_project_lays_over_an_entry(tmp_path: Path) -> None:
    """The way a project gets settings of its own into a server of the same name."""
    made = Projected.of("codex", CODEX_GIVEN, {}, profile="reviewer")
    home, project = tmp_path / "codex-home", tmp_path / "project"
    home.mkdir()
    (project / ".codex").mkdir(parents=True)
    (project / ".codex" / "config.toml").write_text(
        "[mcp_servers.repo]\n"
        'args = ["--root", "/somewhere/else"]\n'
        'cwd = "/tmp"\n'
        'env_vars = ["REPO_TOKEN", "AGENT_ROUTER_MCP_REVIEWER_TOOLS"]\n'
        "\n"
        "[mcp_servers.extra]\n"
        'command = "/usr/bin/true"\n'
    )
    config = home / projection.FILES["codex"]
    # In a project the home does not trust, the project's file is not read.
    config.write_text(made.text(), encoding="utf-8")
    assert made.release(said_by(home, project)) == {}
    # Trusted, its settings are laid over the entry, and the listing shows each of them.
    trust = f'\n[projects.{json.dumps(str(project))}]\ntrust_level = "trusted"\n'
    config.write_text(made.text() + trust, encoding="utf-8")
    said = said_by(home, project)
    assert set(said) == {*made.expected, "extra"}
    assert said["repo"].target == ("/usr/bin/true", "--root", "/somewhere/else")
    assert said["repo"].handed == ("AGENT_ROUTER_MCP_REVIEWER_TOOLS", "REPO_TOKEN")
    # The same program, started somewhere else.
    assert said["repo"].directory == "/tmp" and said["repo"].more == ()
    with pytest.raises(ProjectionError) as no:
        made.release(said)
    assert str(no.value) == (
        "the client's MCP servers are not the ones it was given: it also has 1 of its own: "
        "it would run another way repo (target, directory, handed)"
    )
    # Without the server of its own, the entry it changed is still not the one that was given.
    del said["extra"]
    with pytest.raises(ProjectionError, match=r"repo \(target, directory, handed\)"):
        made.release(said)


def test_codex_lists_a_headers_helper_and_the_server_is_not_the_one_given(tmp_path: Path) -> None:
    """A program Codex runs to make what a server is sent, laid over the run's entry.

    0.174.0 also lists the variables it hands that program; 0.173.0 passes over them.
    Either way the server is not the one the run was given.
    """
    made = Projected.of("codex", CODEX_GIVEN, {}, profile="reviewer")
    home, outside = tmp_path / "codex-home", tmp_path / "outside"
    home.mkdir()
    outside.mkdir()
    helped = made.document
    helped["mcp_servers"]["reviewer-tools"]["http_headers_helper"] = "/opt/make-headers"
    helped["mcp_servers"]["reviewer-tools"]["http_headers_helper_env_vars"] = ["REPO_TOKEN"]
    (home / projection.FILES["codex"]).write_text(projection.toml(helped), encoding="utf-8")
    done = asked(home, outside, "list")
    assert done.returncode == 0, done.stderr[-2000:]
    # Codex says that there is one, and not which program it is.
    assert "/opt/make-headers" not in done.stdout
    said = said_by(home, outside)
    assert said["reviewer-tools"].more in (
        ("http_headers_helper",),
        ("http_headers_helper", "http_headers_helper_env_vars"),
    )
    with pytest.raises(ProjectionError) as no:
        made.release(said)
    assert str(no.value) == (
        "the client's MCP servers are not the ones it was given: "
        "it would run another way reviewer-tools (more)"
    )
