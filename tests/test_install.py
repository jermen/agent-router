"""The MCP entry and the bundle copy: written once, by one writer, beside what is not ours."""

from __future__ import annotations

import errno
import json
import os
import shlex
import shutil
import subprocess
import threading
import time
import tomllib
from pathlib import Path
from typing import Any

import pytest

from agent_router import cli
from agent_router.client import install
from agent_router.client.install import InstallError, Target

OTHER_JSON = {
    "mcpServers": {
        "gridctl": {"type": "http", "url": "http://127.0.0.1:8180/mcp"},
        "notes": {"command": "notes-server", "args": ["--stdio"], "env": {"NOTES": "1"}},
    },
    "somethingElse": {"kept": [1, 2.5, None, True, "žluťoučký"]},
}
OTHER_TOML = """\
# what the person wrote, with their comment
model = "gpt-6.2-astra"   # and this one

[mcp_servers.notes]
command = "notes-server"
args = ["--stdio"]

[mcp_servers.notes.env]
NOTES = "1"

[profiles.quiet]
approval_policy = "never"
"""


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A user of their own: no test reads or writes the files of whoever runs it."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / "state"))
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "AGENT_ROUTER_CONFIG_DIR"):
        monkeypatch.delenv(name, raising=False)
    return home


def project(base: Path, name: str = "project") -> Path:
    root = base / name
    root.mkdir(parents=True)
    return root


#: What status says of a project's file while Codex was not told to trust the project.
UNTRUSTED = "; codex reads it once it is told to trust this project"


def trust(home: Path, root: Path, level: str = "trusted") -> None:
    """What Codex writes into its user file when a person answers its question about a project."""
    (home / ".codex").mkdir(exist_ok=True)
    with (home / ".codex/config.toml").open("a") as file:
        file.write(f'\n[projects.{json.dumps(str(root))}]\ntrust_level = "{level}"\n')


def files(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def of(root: Path, client: str) -> Target:
    (target,) = [t for t in install.targets(root, (client,)) if t.ours]
    return target


def read(target: Target) -> dict[str, Any]:
    text = target.path.read_text(encoding="utf-8")
    document: dict[str, Any] = tomllib.loads(text) if target.toml else json.loads(text)
    return document


WANTED = install.entry()
#: The same entry as it is written into a file of Codex: it asks for the
#: variables that select an installation, which Codex does not hand on unasked.
CODEX = install.written("codex", WANTED)


def test_the_entry_is_how_a_client_starts_the_front_end(tmp_path: Path) -> None:
    assert WANTED == {"command": "agent-router", "args": ["mcp", "serve"]}
    bound = install.entry(config_dir=str(tmp_path / "my config"), submit=True)
    assert bound["args"] == ["mcp", "serve", "--dir", str(tmp_path / "my config"), "--submit"]
    # The command line of the entry is one this program takes.
    parsed = cli.build_parser().parse_args(bound["args"])
    assert parsed.run is cli._mcp_serve
    assert (parsed.dir, parsed.submit) == (str(tmp_path / "my config"), True)


def test_a_clean_project_gets_one_entry_for_each_client(tmp_path: Path) -> None:
    root = project(tmp_path)
    for client in install.CLIENTS:
        target = of(root, client)
        assert install.state(target, WANTED) == "absent"
        assert install.install(target, WANTED) == "absent"
        assert install.state(target, WANTED) == "installed"
    assert json.loads((root / ".mcp.json").read_text()) == {"mcpServers": {"agent-router": WANTED}}
    assert tomllib.loads((root / ".codex/config.toml").read_text()) == {
        "mcp_servers": {"agent-router": CODEX}
    }
    assert sorted(files(root)) == [".codex/config.toml", ".mcp.json"]
    # Again: nothing is written a second time.
    before = files(root)
    for client in install.CLIENTS:
        assert install.install(of(root, client), WANTED) == "installed"
    assert files(root) == before
    # Out again: a project that had nothing has nothing.
    for client in install.CLIENTS:
        assert install.remove(of(root, client)) == "installed"
        assert install.remove(of(root, client)) == "absent"
    assert files(root) == {} and not (root / ".codex").exists()
    assert json.loads(install.record_file().read_text()) == {}


def test_what_this_machine_wrote_is_kept_for_its_user_alone(tmp_path: Path, home: Path) -> None:
    root = project(tmp_path)
    install.install(of(root, "claude-code"), WANTED)
    record = install.record_file()
    assert record == home / "state/agent-router/client-entries.json"
    assert record.stat().st_mode & 0o777 == 0o600
    assert json.loads(record.read_text()) == {
        f"claude-code:{root / '.mcp.json'}": {"entry": WANTED, "created": True, "table": True}
    }


def test_everything_else_in_a_file_keeps_its_value(tmp_path: Path) -> None:
    root = project(tmp_path)
    (root / ".mcp.json").write_text(json.dumps(OTHER_JSON), encoding="utf-8")
    (root / ".codex").mkdir()
    (root / ".codex/config.toml").write_text(OTHER_TOML, encoding="utf-8")
    claude, codex = of(root, "claude-code"), of(root, "codex")
    install.install(claude, WANTED)
    install.install(codex, WANTED)

    written = read(claude)
    assert written["mcpServers"].pop("agent-router") == WANTED
    assert written == OTHER_JSON
    # A TOML file keeps its text, comments and all: the entry is added after it.
    text = (root / ".codex/config.toml").read_text(encoding="utf-8")
    assert text.startswith(OTHER_TOML)
    settings = read(codex)
    assert settings["mcp_servers"].pop("agent-router") == CODEX
    assert settings == tomllib.loads(OTHER_TOML)

    assert install.remove(claude) == "installed"
    assert install.remove(codex) == "installed"
    assert read(claude) == OTHER_JSON
    assert (root / ".codex/config.toml").read_text(encoding="utf-8") == OTHER_TOML


def test_two_projects_have_an_entry_each(tmp_path: Path) -> None:
    one, two = project(tmp_path, "one"), project(tmp_path / "deeper" / "down", "two")
    here = install.entry(config_dir=str(tmp_path / "config-one"))
    there = install.entry(config_dir=str(tmp_path / "config-two"), submit=True)
    for client in install.CLIENTS:
        install.install(of(one, client), here)
        install.install(of(two, client), there)
    assert read(of(one, "claude-code"))["mcpServers"]["agent-router"] == here
    assert read(of(two, "codex"))["mcp_servers"]["agent-router"] == there
    assert install.state(of(one, "codex"), here) == "installed"
    # What one project has says nothing about the other.
    for client in install.CLIENTS:
        install.remove(of(one, client))
        assert install.state(of(one, client), here) == "absent"
        assert install.state(of(two, client), there) == "installed"


@pytest.mark.parametrize("client", install.CLIENTS)
def test_an_entry_written_with_other_options_is_updated(tmp_path: Path, client: str) -> None:
    root = project(tmp_path)
    target = of(root, client)
    install.install(target, WANTED)
    newer = install.entry(config_dir=str(tmp_path / "config"), submit=True)
    assert install.state(target, newer) == "outdated"
    assert install.install(target, newer) == "outdated"
    assert install.state(target, newer) == "installed"
    assert read(target)[install._servers(target)] == {"agent-router": newer}
    # Still the file this command made: it goes with the entry.
    install.remove(target)
    assert not target.path.exists()


@pytest.mark.parametrize("client", install.CLIENTS)
def test_an_entry_somebody_changed_is_left_alone(tmp_path: Path, client: str) -> None:
    root = project(tmp_path)
    target = of(root, client)
    install.install(target, WANTED)
    edited = target.path.read_text().replace('"serve"', '"serve", "--submit"')
    target.path.write_text(edited)
    assert install.state(target, WANTED) == "drifted"
    with pytest.raises(InstallError, match="was changed since.*--force replaces it"):
        install.install(target, WANTED)
    with pytest.raises(InstallError, match="was changed since.*--force removes it"):
        install.remove(target)
    assert target.path.read_text() == edited
    # The change happens to be what is wanted now: then it is simply installed.
    assert install.state(target, install.entry(submit=True)) == "installed"
    # The person says so: it is replaced, and is this command's again.
    assert install.install(target, WANTED, force=True) == "drifted"
    assert install.state(target, WANTED) == "installed"
    target.path.write_text(edited)
    assert install.remove(target, force=True) == "drifted"
    assert install.state(target, WANTED) == "absent"


def test_an_entry_of_another_writer_is_left_alone(tmp_path: Path) -> None:
    """A gateway may serve the router under the same name. Its entry is not this command's."""
    root = project(tmp_path)
    gateway = {"type": "http", "url": "http://127.0.0.1:8180/groups/agent-router/mcp"}
    theirs = {"mcpServers": {**OTHER_JSON["mcpServers"], "agent-router": gateway}}
    (root / ".mcp.json").write_text(json.dumps(theirs, indent=4), encoding="utf-8")
    before = (root / ".mcp.json").read_bytes()
    target = of(root, "claude-code")
    assert install.state(target, WANTED) == "foreign"
    with pytest.raises(InstallError, match="was not written by this command"):
        install.install(target, WANTED)
    with pytest.raises(InstallError, match="was not written by this command"):
        install.remove(target)
    assert (root / ".mcp.json").read_bytes() == before
    assert not install.record_file().exists()
    # Replaced on the person's word, and the gateway's own entry stays as it is.
    assert install.install(target, WANTED, force=True) == "foreign"
    assert read(target)["mcpServers"] == {**OTHER_JSON["mcpServers"], "agent-router": WANTED}
    # The file was there before: it stays when the entry goes.
    install.remove(target)
    assert read(target) == {"mcpServers": OTHER_JSON["mcpServers"]}


def test_an_entry_that_is_already_as_wanted_is_taken_over(tmp_path: Path) -> None:
    """A colleague committed the file. It reads as installed here too, and nothing is rewritten."""
    root = project(tmp_path)
    committed = json.dumps({"mcpServers": {"agent-router": WANTED}}, indent=8)
    (root / ".mcp.json").write_text(committed, encoding="utf-8")
    target = of(root, "claude-code")
    assert install.state(target, WANTED) == "installed"
    # Not this machine's to take out, until its person installs it here.
    with pytest.raises(InstallError, match="was not written by this command"):
        install.remove(target)
    assert install.install(target, WANTED) == "installed"
    assert (root / ".mcp.json").read_text(encoding="utf-8") == committed
    assert install.remove(target) == "installed"
    # It made neither the file nor the table of servers in it, so both stay.
    assert json.loads((root / ".mcp.json").read_text()) == {"mcpServers": {}}


def test_an_entry_that_was_taken_out_by_hand_is_written_again(tmp_path: Path) -> None:
    root = project(tmp_path)
    (root / ".mcp.json").write_text(json.dumps(OTHER_JSON), encoding="utf-8")
    target = of(root, "claude-code")
    install.install(target, WANTED)
    (root / ".mcp.json").write_text(json.dumps(OTHER_JSON), encoding="utf-8")
    assert install.state(target, WANTED) == "missing"
    assert install.install(target, WANTED) == "missing"
    assert install.state(target, WANTED) == "installed"
    (root / ".mcp.json").write_text(json.dumps(OTHER_JSON), encoding="utf-8")
    # Removing what is already gone only forgets it.
    assert install.remove(target) == "missing"
    assert install.state(target, WANTED) == "absent"
    assert read(target) == OTHER_JSON


THEIRS = '[mcp_servers.agent-router]\ncommand = "other"\n'


@pytest.mark.parametrize(
    "text",
    [
        OTHER_TOML + '\n[mcp_servers]\nagent-router = { command = "other" }\n',
        'mcp_servers.agent-router.command = "other"\n' + OTHER_TOML,
        OTHER_TOML + '\n[mcp_servers."agent-router"]\ncommand = "other"\n',
        OTHER_TOML + "\n" + THEIRS + '\n[[mcp_servers.agent-router.more]]\nA = "1"\n',
        OTHER_TOML + "\n" + THEIRS + 'args = [\n  "a",\n[1],\n]\n',
    ],
    ids=["inline", "dotted", "quoted", "with an array of tables", "an array over lines"],
)
def test_a_table_this_command_cannot_cut_out_is_not_cut(tmp_path: Path, text: str) -> None:
    """Codex's file is changed as text. A form that text cannot follow is refused whole."""
    root = project(tmp_path)
    (root / ".codex").mkdir()
    assert tomllib.loads(text)["mcp_servers"]["agent-router"]["command"] == "other"
    (root / ".codex/config.toml").write_text(text, encoding="utf-8")
    target = of(root, "codex")
    assert install.state(target, WANTED) == "foreign"
    for change in (
        lambda: install.install(target, WANTED, force=True),
        lambda: install.remove(target, force=True),
    ):
        with pytest.raises(InstallError, match="cannot be changed safely; nothing was written"):
            change()
    assert (root / ".codex/config.toml").read_text(encoding="utf-8") == text
    assert not install.record_file().exists()


def test_an_entry_is_cut_out_with_its_own_tables_and_nothing_of_its_neighbours(
    tmp_path: Path,
) -> None:
    """The reviewer's case: a comment after the entry introduces the next table. It stays."""
    root = project(tmp_path)
    (root / ".codex").mkdir()
    file = root / ".codex/config.toml"
    file.write_text(OTHER_TOML, encoding="utf-8")
    target = of(root, "codex")
    install.install(target, WANTED)
    later = (
        "\n# the review profile: slow and careful\n# (two lines of it)\n"
        '[profiles.review]\nmodel = "gpt-6.2-astra"  # the big one\n\n# the last word\n'
    )
    file.write_text(file.read_text(encoding="utf-8") + later, encoding="utf-8")
    assert install.state(target, WANTED) == "installed"
    assert install.remove(target) == "installed"
    assert file.read_text(encoding="utf-8") == OTHER_TOML + later
    # Somebody's entry with a table of its own below it, replaced on the person's word:
    # the entry goes with its table, and the comment that follows is the next table's.
    theirs = OTHER_TOML + "\n" + THEIRS + '\n[mcp_servers.agent-router.env]\nA = "1"\n' + later
    file.write_text(theirs, encoding="utf-8")
    assert install.install(target, WANTED, force=True) == "foreign"
    assert file.read_text(encoding="utf-8").startswith(OTHER_TOML + later)
    assert read(target)["mcp_servers"]["agent-router"] == CODEX
    assert install.remove(target) == "installed"
    assert file.read_text(encoding="utf-8") == OTHER_TOML + later


def test_a_table_of_servers_that_was_there_stays_and_one_of_another_type_is_refused(
    tmp_path: Path,
) -> None:
    root = project(tmp_path)
    file = root / ".mcp.json"
    target = of(root, "claude-code")
    # An empty table the person had: there before, there after.
    for before in ({"mcpServers": {}}, {"mcpServers": {}, "other": 1}):
        file.write_text(json.dumps(before), encoding="utf-8")
        assert install.install(target, WANTED) == "absent"
        assert read(target)["mcpServers"] == {"agent-router": WANTED}
        assert install.remove(target) == "installed"
        assert read(target) == before
    # A file without one gets one for the entry, and loses it with the entry.
    file.write_text(json.dumps({"other": 1}), encoding="utf-8")
    install.install(target, WANTED)
    install.remove(target)
    assert read(target) == {"other": 1}
    # What is there under the name and is not a table is the person's. It is not replaced.
    for value in (False, [], "servers", 0, None):
        text = json.dumps({"mcpServers": value, "other": 1})
        file.write_text(text, encoding="utf-8")
        assert install.state(target, WANTED) == "absent"
        with pytest.raises(InstallError, match="is not a table of servers; nothing was"):
            install.install(target, WANTED, force=True)
        # There is no entry to take out, and nothing is written to find that out.
        assert install.remove(target, force=True) == "absent"
        assert file.read_text(encoding="utf-8") == text
    (root / ".codex").mkdir()
    (root / ".codex/config.toml").write_text("mcp_servers = false\n", encoding="utf-8")
    with pytest.raises(InstallError, match="is not a table of servers"):
        install.install(of(root, "codex"), WANTED)
    assert (root / ".codex/config.toml").read_text() == "mcp_servers = false\n"
    assert json.loads(install.record_file().read_text()) == {}


def test_installs_at_the_same_time_all_keep_their_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's case: two installers read the record, and the second one's write wins."""
    replace = install._replace

    def slow(path: Path, text: str, mode: int | None = None, **more: Any) -> None:
        if path == install.record_file():
            time.sleep(0.02)
        replace(path, text, mode, **more)

    monkeypatch.setattr(install, "_replace", slow)
    roots = [project(tmp_path, f"project-{number}") for number in range(8)]
    failures: list[BaseException] = []

    def one(root: Path) -> None:
        try:
            for client in install.CLIENTS:
                install.install(of(root, client), WANTED)
        except BaseException as error:
            failures.append(error)

    threads = [threading.Thread(target=one, args=(root,)) for root in roots]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert failures == []
    records = json.loads(install.record_file().read_text())
    assert sorted(records) == sorted(
        of(root, client).key for root in roots for client in install.CLIENTS
    )
    # Every one of them is this machine's to take out again, without force.
    for root in roots:
        for client in install.CLIENTS:
            assert install.remove(of(root, client)) == "installed"
    assert json.loads(install.record_file().read_text()) == {}


class Crash(Exception):
    """The process went away at this point."""


@pytest.mark.parametrize("client", install.CLIENTS)
@pytest.mark.parametrize("step", ["before the file", "after the file"])
def test_an_install_that_stopped_halfway_is_finished_without_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: str, step: str
) -> None:
    root = project(tmp_path)
    target = of(root, client)
    record, replace = install._record, install._replace

    def crash_after_the_file(found: Target, written: dict[str, Any] | None) -> None:
        if written is not None and "replaces" not in written:
            raise Crash
        record(found, written)

    def crash_before_the_file(path: Path, text: str, mode: int | None = None, **more: Any) -> None:
        if path == target.path:
            raise Crash
        replace(path, text, mode, **more)

    def broken() -> None:
        if step == "after the file":
            monkeypatch.setattr(install, "_record", crash_after_the_file)
        else:
            monkeypatch.setattr(install, "_replace", crash_before_the_file)

    def mended() -> None:
        monkeypatch.setattr(install, "_record", record)
        monkeypatch.setattr(install, "_replace", replace)

    # A first install into a project that had no file.
    broken()
    with pytest.raises(Crash):
        install.install(target, WANTED)
    mended()
    # What was about to be written is known to be this command's, whichever side it stopped on.
    assert install.state(target, WANTED) == ("installed" if step == "after the file" else "missing")
    install.install(target, WANTED)
    assert install.state(target, WANTED) == "installed"
    # An upgrade that stopped: the old entry or the new one is in the file, and both are ours.
    newer = install.entry(submit=True)
    broken()
    with pytest.raises(Crash):
        install.install(target, newer)
    mended()
    assert install.state(target, newer) == ("installed" if step == "after the file" else "outdated")
    assert install.install(target, newer) != "foreign"
    assert install.state(target, newer) == "installed"
    # It is still known that the file was made for the entry: it goes with it.
    assert install.remove(target) == "installed"
    assert not target.path.exists() and files(root) == {}
    assert json.loads(install.record_file().read_text()) == {}


@pytest.mark.parametrize("client", install.CLIENTS)
def test_a_file_that_changed_while_the_command_ran_is_not_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: str
) -> None:
    root = project(tmp_path)
    target = of(root, client)
    target.path.parent.mkdir(exist_ok=True)
    theirs = 'model = "m"\n' if target.toml else '{"other": 1}'
    newer = 'model = "n"\n' if target.toml else '{"other": 2}'
    target.path.write_text(theirs)
    record = install._record

    def meanwhile(found: Target, written: dict[str, Any] | None) -> None:
        record(found, written)
        # The client, or the person, saves the file between the reading and the writing.
        target.path.write_text(newer)

    monkeypatch.setattr(install, "_record", meanwhile)
    with pytest.raises(InstallError, match="was changed while this command ran"):
        install.install(target, WANTED)
    assert target.path.read_text() == newer
    monkeypatch.setattr(install, "_record", record)
    # Nothing is lost by it: the next install writes the entry beside the newer text.
    assert install.install(target, WANTED) == "missing"
    assert install.remove(target) == "installed"
    assert target.path.read_text().strip() == (
        newer.strip() if target.toml else '{\n  "other": 2\n}'
    )


def test_a_record_that_cannot_be_kept_stops_the_install_before_the_file(
    tmp_path: Path, home: Path
) -> None:
    root = project(tmp_path)
    (home / "state").mkdir()
    (home / "state/agent-router").write_text("in the way")
    with pytest.raises(InstallError, match="keeps what was installed"):
        install.install(of(root, "claude-code"), WANTED)
    assert files(root) == {}


def test_an_empty_table_of_servers_is_no_obstacle(tmp_path: Path) -> None:
    root = project(tmp_path)
    (root / ".codex").mkdir()
    text = 'model = "m"\n\n[mcp_servers]\n'
    (root / ".codex/config.toml").write_text(text, encoding="utf-8")
    target = of(root, "codex")
    install.install(target, WANTED)
    assert read(target) == {"model": "m", "mcp_servers": {"agent-router": CODEX}}
    install.remove(target)
    assert (root / ".codex/config.toml").read_text(encoding="utf-8") == text


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{not json", "cannot be read as its client reads it"),
        ("[1, 2]", "is not a table of settings"),
        ('{"mcpServers": {"agent-router": "a string"}}', "that is not a server"),
        (b"\xff\xfe".decode("latin-1"), "cannot be read"),
    ],
)
def test_a_file_that_cannot_be_understood_is_not_touched(
    tmp_path: Path, content: str, message: str
) -> None:
    root = project(tmp_path)
    (root / ".mcp.json").write_bytes(content.encode("latin-1"))
    target = of(root, "claude-code")
    for change in (
        lambda: install.state(target, WANTED),
        lambda: install.install(target, WANTED, force=True),
        lambda: install.remove(target, force=True),
    ):
        with pytest.raises(InstallError, match=message):
            change()
    assert (root / ".mcp.json").read_bytes() == content.encode("latin-1")


def test_nothing_is_written_through_a_link(tmp_path: Path) -> None:
    root, elsewhere = project(tmp_path), project(tmp_path, "elsewhere")
    (elsewhere / "mcp.json").write_text("{}")
    (root / ".mcp.json").symlink_to(elsewhere / "mcp.json")
    (root / ".codex").symlink_to(elsewhere, target_is_directory=True)
    for client in install.CLIENTS:
        with pytest.raises(InstallError, match="is reached through a link"):
            install.install(of(root, client), WANTED, force=True)
        with pytest.raises(InstallError, match="is reached through a link"):
            install.remove(of(root, client), force=True)
    assert files(elsewhere) == {"mcp.json": b"{}"}


def test_a_clients_own_file_is_read_and_never_written(tmp_path: Path, home: Path) -> None:
    root = project(tmp_path)
    claude, codex = (t for t in install.targets(root) if not t.ours)
    assert (claude.path, codex.path) == (home / ".claude.json", home / ".codex/config.toml")
    assert install.state(claude, WANTED) == "absent"
    # The entry as `claude mcp add` writes it is the same server (Claude Code 2.1.334).
    native = {"type": "stdio", "command": "agent-router", "args": ["mcp", "serve"], "env": {}}
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {"agent-router": native}}))
    assert install.state(claude, WANTED) == "installed"
    for other in ({**native, "env": {"A": "1"}}, {**native, "type": "http"}):
        (home / ".claude.json").write_text(json.dumps({"mcpServers": {"agent-router": other}}))
        assert install.state(claude, WANTED) == "foreign"
    (home / ".claude.json").unlink()
    # What the client itself would be told to run, as a shell reads it.
    bound = install.entry(config_dir="/srv/my config")
    assert claude.native(WANTED) == (
        "claude mcp add --scope user agent-router -- agent-router mcp serve"
    )
    assert codex.native(bound) == (
        "codex mcp add agent-router -- agent-router mcp serve --dir '/srv/my config'"
    )
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {"agent-router": WANTED}}))
    (home / ".codex").mkdir()
    (home / ".codex/config.toml").write_text('[mcp_servers.agent-router]\ncommand = "x"\n')
    before = files(home)
    assert install.state(claude, WANTED) == "installed"
    assert install.state(codex, WANTED) == "foreign"
    for target in (claude, codex):
        with pytest.raises(InstallError, match="is written by its client; add the entry"):
            install.install(target, WANTED, force=True)
        with pytest.raises(InstallError, match="is written by its client; remove the entry"):
            install.remove(target, force=True)
    assert files(home) == before


def test_a_client_is_looked_for_where_it_keeps_its_own_files(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's case: with CODEX_HOME or CLAUDE_CONFIG_DIR the client writes elsewhere."""
    root = project(tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude work"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-work"))
    claude, codex = (t for t in install.targets(root) if not t.ours)
    assert claude.path == tmp_path / "claude work/.claude.json"
    assert codex.path == tmp_path / "codex-work/config.toml"
    assert install.hook_files(root, "claude-code")[-1] == tmp_path / "claude work/settings.json"
    assert install.hook_files(root, "codex")[-2:] == [
        tmp_path / "codex-work/hooks.json",
        tmp_path / "codex-work/config.toml",
    ]
    for place in (tmp_path / "claude work", home / ".claude"):
        (place / "skills/autoroute").mkdir(parents=True)
        (place / "skills/autoroute/SKILL.md").write_text("---\nname: autoroute\n---\n")
    assert install.commands(root, "claude-code") == [
        tmp_path / "claude work/skills/autoroute/SKILL.md"
    ]
    # Each client's default file is its own all the same: it is never a project's.
    for target in (claude, codex):
        with pytest.raises(InstallError, match="is written by its client"):
            install.install(target, WANTED, force=True)


def test_a_project_whose_file_is_the_clients_own_is_not_written(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reviewer's case: installing from the home directory selected ~/.codex/config.toml."""
    listed = install.targets(home, ("codex",))
    assert [(target.path, target.ours) for target in listed] == [
        (home / ".codex/config.toml", False)
    ]
    # Said by a name that is not the file's own, it is the same file.
    (tmp_path / "also-home").symlink_to(home, target_is_directory=True)
    for path in (home / ".codex/config.toml", tmp_path / "also-home/.codex/config.toml"):
        with pytest.raises(InstallError, match="is written by its client; add the entry"):
            install.install(Target("codex", path, True), WANTED, force=True)
        with pytest.raises(InstallError, match="is written by its client; remove the entry"):
            install.remove(Target("codex", path, True), force=True)
    # A client told to keep its files in a project makes that project's file its own.
    root = project(tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(root / ".codex"))
    assert [target.ours for target in install.targets(root, ("codex",))] == [False]
    monkeypatch.delenv("CODEX_HOME")
    assert [target.ours for target in install.targets(root, ("codex",))] == [True, False]

    status, out, err = ran(capsys, "install", "--project", str(home))
    assert status == 1
    assert out == f"claude-code  {home}/.mcp.json: installed\n"
    assert err == (
        f"FAIL {home}/.codex/config.toml is where this project's entry would go, and it is "
        "written by its client. Use the client's own command: "
        "codex mcp add agent-router -- agent-router mcp serve\n"
    )
    assert not (home / ".codex").exists()
    # Asked to take it out, it names the client's command that takes it out.
    status, out, err = ran(capsys, "remove", "--project", str(home))
    assert status == 1 and not (home / ".mcp.json").exists()
    assert err.endswith("Use the client's own command: codex mcp remove agent-router\n")
    claude, codex = (t for t in install.targets(project(tmp_path, "any")) if not t.ours)
    assert claude.native_removal() == "claude mcp remove --scope user agent-router"


def test_the_hook_is_found_where_a_client_reads_hooks(tmp_path: Path, home: Path) -> None:
    root = project(tmp_path)
    assert install.hooks(root, "claude-code") == install.hooks(root, "codex") == []

    def group(command: str, **more: Any) -> dict[str, Any]:
        return {"hooks": [{"type": "command", "command": command, "timeout": 30, **more}]}

    (root / ".claude").mkdir()
    (root / ".claude/settings.json").write_text(
        json.dumps(
            {
                "permissions": {"allow": ["Bash(ls:*)"]},
                "hooks": {
                    "PreToolUse": [group("agent-router-hook --client claude-code")],
                    "UserPromptSubmit": [
                        group("echo agent-router-hook"),
                        group("agent-router-hook --client claude-code --bundle-version 0.1.0"),
                        group(
                            "/opt/venv/bin/agent-router-hook",
                            args=["--client", "codex", "--bundle-version", "0.0.9"],
                        ),
                    ],
                },
            }
        )
    )
    (root / ".codex").mkdir()
    (root / ".codex/hooks.json").write_text(
        json.dumps({"hooks": {"UserPromptSubmit": [group("agent-router-hook --client codex")]}})
    )
    (home / ".codex").mkdir()
    (home / ".codex/config.toml").write_text(
        "[[hooks.UserPromptSubmit]]\n[[hooks.UserPromptSubmit.hooks]]\n"
        'type = "command"\ncommand = "agent-router-hook --client codex --bundle-version 0.1.0"\n'
    )
    (home / ".codex/hooks.json").write_text("not json")
    settings = root / ".claude/settings.json"
    assert install.hooks(root, "claude-code") == [
        install.Hook(settings, "claude-code", "0.1.0", None, None),
        install.Hook(settings, "codex", "0.0.9", None, None),
    ]
    assert install.hooks(root, "codex") == [
        install.Hook(root / ".codex/hooks.json", "codex", None, None, None),
        install.Hook(home / ".codex/config.toml", "codex", "0.1.0", None, None),
    ]
    # A handler names its installation, and one the hook would refuse is known to be that.
    (root / ".codex/hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "UserPromptSubmit": [
                        group("agent-router-hook --client codex --config-dir '/srv/my config'"),
                        group("agent-router-hook --client codex --mode execute"),
                        group("agent-router-hook --client codex --bundle-version"),
                    ]
                }
            }
        )
    )
    first, second, third = install.hooks(root, "codex")[:3]
    assert (first.config_dir, first.problem) == ("/srv/my config", None)
    assert second.problem == "unknown or empty option --mode"
    assert third.problem == "every option takes a value"


def test_the_generated_command_is_found_for_the_project_and_for_the_user(
    tmp_path: Path, home: Path
) -> None:
    root = project(tmp_path)
    assert install.commands(root, "claude-code") == install.commands(root, "codex") == []
    for place in (root / ".claude", home / ".claude", home / ".agents"):
        (place / "skills/autoroute").mkdir(parents=True)
        (place / "skills/autoroute/SKILL.md").write_text("---\nname: autoroute\n---\n")
    assert install.commands(root, "claude-code") == [
        root / ".claude/skills/autoroute/SKILL.md",
        home / ".claude/skills/autoroute/SKILL.md",
    ]
    assert install.commands(root, "codex") == [home / ".agents/skills/autoroute/SKILL.md"]


def test_the_bundle_is_copied_into_a_directory_of_its_own(tmp_path: Path) -> None:
    root = project(tmp_path)
    to = root / "vendor/autoroute-client"
    assert install.place(to) == "written"
    shipped = files(install.bundle_source())
    assert files(to) == shipped
    assert sorted(shipped) == [
        ".ai-rulez/commands/autoroute.md",
        ".ai-rulez/config.toml",
        "README.md",
        "manifest.toml",
    ]
    assert install.bundle_version(to) == install.bundle_version() == "0.1.0"
    assert install.place(to) == "same"

    # An older copy, or one somebody edited, with a file that is no longer part of it.
    older = (to / "manifest.toml").read_text().replace('version = "0.1.0"', 'version = "0.0.9"', 1)
    (to / "manifest.toml").write_text(older)
    (to / ".ai-rulez/commands/retired.md").write_text("an old command\n")
    with pytest.raises(InstallError, match=r"holds version 0\.0\.9 .*--replace replaces it"):
        install.place(to)
    assert (to / ".ai-rulez/commands/retired.md").exists()
    assert install.place(to, replace=True) == "replaced"
    assert files(to) == shipped


def test_only_a_copy_of_the_bundle_is_ever_replaced(tmp_path: Path) -> None:
    root = project(tmp_path)
    (root / "README.md").write_text("the project's own\n")
    (root / "src").mkdir()
    (root / "src/main.py").write_text("print()\n")
    before = files(root)
    for replace in (False, True):
        with pytest.raises(InstallError, match="holds other files"):
            install.place(root, replace=replace)
    (root / "file").write_text("x")
    with pytest.raises(InstallError, match="is not a directory"):
        install.place(root / "file", replace=True)
    (root / "link").symlink_to(root / "src", target_is_directory=True)
    with pytest.raises(InstallError, match="is a link; the bundle is not written through one"):
        install.place(root / "link", replace=True)
    copy = root / "vendor/autoroute-client"
    install.place(copy)
    (copy / "extra").symlink_to(root / "README.md")
    with pytest.raises(InstallError, match="is a link"):
        install.place(copy, replace=True)
    (copy / "extra").unlink()
    (root / "link").unlink()
    (root / "file").unlink()
    assert {name: content for name, content in files(root).items() if "vendor" not in name} == (
        before
    )


def test_the_bundle_is_not_written_through_a_link_on_the_way(tmp_path: Path) -> None:
    """The reviewer's case: the destination was checked, and the directories above it were not."""
    root, elsewhere = project(tmp_path), project(tmp_path, "elsewhere")
    (root / "vendor").symlink_to(elsewhere, target_is_directory=True)
    for replace in (False, True):
        with pytest.raises(InstallError, match="vendor is a link"):
            install.place(root / "vendor/autoroute-client", replace=replace, within=root)
    assert files(elsewhere) == {}
    # Further up as well, and through a path that says it another way.
    (root / "vendor").unlink()
    (root / "third").mkdir()
    (root / "third/party").symlink_to(elsewhere, target_is_directory=True)
    for to in (root / "third/party/x/bundle", root / "third/../third/party/bundle"):
        with pytest.raises(InstallError, match="party is a link"):
            install.place(to, within=root)
    assert files(elsewhere) == {}
    # A project that is itself reached through a link is the person's own path to it.
    (tmp_path / "alias").symlink_to(root, target_is_directory=True)
    assert install.place(tmp_path / "alias/vendor/autoroute-client", within=tmp_path / "alias") == (
        "written"
    )
    assert files(root / "vendor/autoroute-client") == files(install.bundle_source())
    # Outside any project the person names the place, and it is followed to where it is.
    (tmp_path / "share").symlink_to(elsewhere, target_is_directory=True)
    assert install.place(tmp_path / "share/bundle") == "written"
    assert files(elsewhere / "bundle") == files(install.bundle_source())
    (tmp_path / "last").symlink_to(elsewhere / "bundle", target_is_directory=True)
    with pytest.raises(InstallError, match="last is a link"):
        install.place(tmp_path / "last", replace=True)


def test_replacing_a_bundle_writes_into_no_file_that_was_there(tmp_path: Path) -> None:
    """The reviewer's case: a changed file was rewritten in place, under all of its names."""
    root = project(tmp_path)
    to = root / "vendor/autoroute-client"
    install.place(to, within=root)
    (to / "README.md").write_text("an older text\n")
    os.link(to / "README.md", tmp_path / "the-same-file-elsewhere")
    assert install.place(to, replace=True, within=root) == "replaced"
    assert files(to) == files(install.bundle_source())
    assert (tmp_path / "the-same-file-elsewhere").read_text() == "an older text\n"
    assert sorted(path.name for path in (root / "vendor").iterdir()) == ["autoroute-client"]


def test_a_bundle_that_cannot_be_replaced_is_left_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's case: old files were deleted, and then the upgrade failed."""
    root = project(tmp_path)
    to = root / "vendor/autoroute-client"
    install.place(to, within=root)
    # An older layout: a directory where this version has a file.
    (to / "README.md").unlink()
    (to / "README.md").mkdir()
    (to / "README.md/part-one.md").write_text("an older layout\n")
    older = files(to)
    rename = os.rename

    def fails_to_put_the_new_one_in_place(source: Any, destination: Any) -> None:
        if ".new." in str(source):
            raise OSError(28, "No space left on device")
        rename(source, destination)

    monkeypatch.setattr(os, "rename", fails_to_put_the_new_one_in_place)
    with pytest.raises(InstallError, match="could not be written .*was put back"):
        install.place(to, replace=True, within=root)
    monkeypatch.setattr(os, "rename", rename)
    # The old bundle, whole, and nothing beside it.
    assert files(to) == older and install.bundle_version(to) == "0.1.0"
    assert sorted(path.name for path in (root / "vendor").iterdir()) == ["autoroute-client"]
    # And the same upgrade, when it can be made, is the new bundle and nothing of the old.
    assert install.place(to, replace=True, within=root) == "replaced"
    assert files(to) == files(install.bundle_source())
    assert sorted(path.name for path in (root / "vendor").iterdir()) == ["autoroute-client"]


def test_a_replacement_that_is_interrupted_puts_the_old_bundle_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's case: interrupted after the old tree was moved aside."""
    root = project(tmp_path)
    to = root / "vendor/autoroute-client"
    install.place(to, within=root)
    (to / "README.md").write_text("an older bundle\n")
    older = files(to)
    rename = os.rename

    def interrupted(source: Any, destination: Any) -> None:
        if ".new." in str(source):
            raise KeyboardInterrupt
        rename(source, destination)

    monkeypatch.setattr(os, "rename", interrupted)
    with pytest.raises(KeyboardInterrupt):
        install.place(to, replace=True, within=root)
    monkeypatch.setattr(os, "rename", rename)
    assert files(to) == older
    assert sorted(path.name for path in (root / "vendor").iterdir()) == ["autoroute-client"]


@pytest.mark.parametrize("moved", [False, True], ids=["before the move", "after the move"])
def test_an_interrupt_while_the_old_bundle_is_moved_aside_loses_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moved: bool
) -> None:
    root = project(tmp_path)
    to = root / "vendor/autoroute-client"
    install.place(to, within=root)
    (to / "README.md").write_text("an older bundle\n")
    older = files(to)
    rename = os.rename

    def interrupted(source: Any, destination: Any) -> None:
        if ".old." in str(destination):
            if moved:
                rename(source, destination)
            raise KeyboardInterrupt
        rename(source, destination)

    monkeypatch.setattr(os, "rename", interrupted)
    with pytest.raises(KeyboardInterrupt):
        install.place(to, replace=True, within=root)
    monkeypatch.setattr(os, "rename", rename)
    assert files(to) == older
    assert sorted(path.name for path in (root / "vendor").iterdir()) == ["autoroute-client"]


def test_an_old_bundle_that_cannot_be_put_back_is_kept_and_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's case: the new one cannot be moved in, and the old one not back."""
    root = project(tmp_path)
    to = root / "vendor/autoroute-client"
    install.place(to, within=root)
    (to / "README.md").write_text("an older bundle\n")
    older = files(to)
    rename = os.rename

    def only_moves_aside(source: Any, destination: Any) -> None:
        if ".new." in str(source) or ".old." in str(source):
            raise OSError(5, "Input/output error")
        rename(source, destination)

    monkeypatch.setattr(os, "rename", only_moves_aside)
    with pytest.raises(InstallError, match="could not be moved back. It is kept whole at") as no:
        install.place(to, replace=True, within=root)
    assert "left as it was" not in str(no.value) and not to.exists()
    # The only copy of the old bundle is where the message says, whole.
    (kept,) = [path for path in (root / "vendor").iterdir() if ".old." in path.name]
    assert str(kept) in str(no.value) and files(kept) == older
    # While it cannot be moved back, nothing is written in its place.
    with pytest.raises(InstallError, match="is kept whole at .* could not be moved back"):
        install.place(to, within=root)
    assert files(kept) == older and not to.exists()
    monkeypatch.setattr(os, "rename", rename)
    # The next run puts it back first. Without --replace that is all it does.
    with pytest.raises(InstallError, match="--replace replaces it"):
        install.place(to, within=root)
    assert files(to) == older
    assert sorted(path.name for path in (root / "vendor").iterdir()) == ["autoroute-client"]
    assert install.place(to, replace=True, within=root) == "replaced"
    assert files(to) == files(install.bundle_source())
    assert sorted(path.name for path in (root / "vendor").iterdir()) == ["autoroute-client"]


def test_a_killed_replacement_is_undone_by_the_next_run(tmp_path: Path) -> None:
    root = project(tmp_path)
    to = root / "vendor/autoroute-client"
    install.place(to, within=root)
    (to / "README.md").write_text("an older bundle\n")
    older = files(to)
    # What a replacement leaves when the process is killed between its two moves.
    os.rename(to, to.with_name(".autoroute-client.old.0123456789abcdef"))
    # Something else of that name is not taken for a bundle.
    (root / "vendor/.autoroute-client.old.notes").mkdir()
    (root / "vendor/.autoroute-client.old.notes/README.md").write_text("mine\n")
    # Nor is a copy a person kept under a name of their own.
    install.place(root / "vendor/.autoroute-client.old.mine", within=root)
    mine = files(root / "vendor/.autoroute-client.old.mine")
    assert install.place(to, replace=True, within=root) == "replaced"
    assert files(to) == files(install.bundle_source()) and older != files(to)
    theirs = [".autoroute-client.old.mine", ".autoroute-client.old.notes", "autoroute-client"]
    assert sorted(path.name for path in (root / "vendor").iterdir()) == theirs
    # Killed after the second move: the new bundle is in place and the old one beside it.
    left = root / "vendor/.autoroute-client.old.fedcba9876543210"
    install.place(left, within=root)
    (left / "README.md").write_text("an older bundle\n")
    assert install.place(to, within=root) == "same"
    assert sorted(path.name for path in (root / "vendor").iterdir()) == theirs
    assert files(root / "vendor/.autoroute-client.old.mine") == mine


def test_what_is_written_has_the_modes_its_user_asked_for(tmp_path: Path) -> None:
    """The reviewer's case: a bundle directory wider than the process's mask allows."""
    root = project(tmp_path)
    to = root / "vendor/autoroute-client"
    before = os.umask(0o077)
    try:
        install.place(to, within=root)
        assert to.stat().st_mode & 0o777 == 0o700
        assert (to / "manifest.toml").stat().st_mode & 0o777 == 0o600
        install.install(of(root, "claude-code"), WANTED)
        assert (root / ".mcp.json").stat().st_mode & 0o777 == 0o600
        os.umask(0o022)
        # A directory that is replaced hands its mode on, whatever the mask is now.
        (to / "README.md").write_text("an older bundle\n")
        assert install.place(to, replace=True, within=root) == "replaced"
        assert to.stat().st_mode & 0o777 == 0o700
        other = root / "vendor/second"
        install.place(other, within=root)
        assert other.stat().st_mode & 0o777 == 0o755
        # A file that is there keeps its mode too.
        install.install(of(root, "claude-code"), install.entry(submit=True))
        assert (root / ".mcp.json").stat().st_mode & 0o777 == 0o600
        install.install(of(root, "codex"), WANTED)
        assert (root / ".codex/config.toml").stat().st_mode & 0o777 == 0o644
    finally:
        os.umask(before)


@pytest.mark.parametrize("client", install.CLIENTS)
@pytest.mark.parametrize("action", ["install", "remove"])
def test_an_entry_somebody_saves_while_the_command_decides_is_not_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: str, action: str
) -> None:
    """The reviewer's case: a save between the ownership check and the edit.

    Whose entry it is, what the new text is and whether the file is still the
    same are all asked of one reading, so a save at any point after it is seen.
    """
    root = project(tmp_path)
    target = of(root, client)
    install.install(target, WANTED)
    theirs = {"command": "their-router", "args": ["serve"]}
    saved = (
        '[mcp_servers.agent-router]\ncommand = "their-router"\nargs = ["serve"]\n'
        if target.toml
        else json.dumps({"mcpServers": {"agent-router": theirs}})
    )
    edited = install._edited

    def after_a_save(*arguments: Any, **more: Any) -> Any:
        target.path.write_text(saved)
        return edited(*arguments, **more)

    monkeypatch.setattr(install, "_edited", after_a_save)
    with pytest.raises(InstallError, match="was changed while this command ran"):
        if action == "install":
            install.install(target, install.entry(submit=True))
        else:
            install.remove(target)
    monkeypatch.setattr(install, "_edited", edited)
    # The owner's entry is there, and it is known to be theirs.
    assert install.present(target) == theirs
    assert install.state(target, install.entry(submit=True)) == "drifted"
    with pytest.raises(InstallError, match="was changed since"):
        install.remove(target)


@pytest.mark.parametrize("client", install.CLIENTS)
def test_an_upgrade_that_fails_twice_is_still_this_commands_to_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: str
) -> None:
    """The reviewer's case: the second failure forgot which entry the file still held."""
    root = project(tmp_path)
    target = of(root, client)
    install.install(target, WANTED)
    newer = install.entry(submit=True)
    replace = install._replace

    def fails(path: Path, text: str, mode: int | None = None, **more: Any) -> None:
        if path == target.path:
            raise OSError(28, "No space left on device")
        replace(path, text, mode, **more)

    monkeypatch.setattr(install, "_replace", fails)
    for _ in range(3):
        with pytest.raises(InstallError, match="cannot be written"):
            install.install(target, newer)
        assert install.state(target, newer) == "outdated"
        assert install.present(target) == install.written(client, WANTED)
    monkeypatch.setattr(install, "_replace", replace)
    assert install.install(target, newer) == "outdated"
    assert install.state(target, newer) == "installed"
    assert install.remove(target) == "installed" and files(root) == {}


def test_a_forced_install_that_failed_does_not_make_the_other_entry_ours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path)
    target = of(root, "claude-code")
    theirs = {"mcpServers": {"agent-router": {"url": "http://x"}}}
    target.path.write_text(json.dumps(theirs))
    replace = install._replace

    def fails(path: Path, text: str, mode: int | None = None, **more: Any) -> None:
        if path == target.path:
            raise OSError(28, "No space left on device")
        replace(path, text, mode, **more)

    monkeypatch.setattr(install, "_replace", fails)
    with pytest.raises(InstallError, match="cannot be written"):
        install.install(target, WANTED, force=True)
    monkeypatch.setattr(install, "_replace", replace)
    # It was never replaced, so it is still somebody else's.
    assert install.state(target, WANTED) == "drifted"
    with pytest.raises(InstallError, match="--force removes it"):
        install.remove(target)
    assert read(target) == theirs


def test_what_an_earlier_version_installed_is_taken_out_whole(tmp_path: Path) -> None:
    """The reviewer's case: a record from before the table of servers was recorded."""
    root = project(tmp_path)
    for client in install.CLIENTS:
        target = of(root, client)
        install.install(target, WANTED)
    records = json.loads(install.record_file().read_text())
    for key, record in records.items():
        entry = install.written(key.split(":")[0], WANTED)
        assert record == {"entry": entry, "created": True, "table": True}
        del record["table"]
    install.record_file().write_text(json.dumps(records))
    for client in install.CLIENTS:
        assert install.remove(of(root, client)) == "installed"
    assert files(root) == {} and json.loads(install.record_file().read_text()) == {}


def test_only_an_empty_mapping_says_nothing(tmp_path: Path, home: Path) -> None:
    """The reviewer's case: values the client refuses read as the entry it would start."""
    native = {"type": "stdio", "command": "agent-router", "args": ["mcp", "serve"]}
    assert install.same({**native, "env": {}}, WANTED) and install.same(native, WANTED)
    for value in (False, [], "", 0, None, {"A": "1"}):
        assert not install.same({**native, "env": value}, WANTED), value
    root = project(tmp_path)
    codex = next(t for t in install.targets(root, ("codex",)) if not t.ours)
    (home / ".codex").mkdir()
    for value in ("false", "[]"):
        (home / ".codex/config.toml").write_text(
            f'[mcp_servers.agent-router]\ncommand = "agent-router"\nargs = ["mcp", "serve"]\n'
            f"env = {value}\n"
        )
        assert install.state(codex, WANTED) == "foreign"


def test_a_hook_command_no_shell_can_read_is_not_a_hook_that_runs(tmp_path: Path) -> None:
    """The reviewer's case: an unclosed quote, read as words all the same."""
    root = project(tmp_path)
    (root / ".claude").mkdir()
    command = 'agent-router-hook --client claude-code --bundle-version 0.1.0 --config-dir "/srv/a'
    (root / ".claude/settings.json").write_text(
        json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{"command": command}]}]}})
    )
    (hook,) = install.hooks(root, "claude-code")
    assert hook.problem == "a shell cannot read the command: No closing quotation"
    assert subprocess.run(["sh", "-n", "-c", command], capture_output=True).returncode != 0


def test_an_entry_reaches_the_installation_its_client_gives_it(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's case: Codex does not hand its environment on to an MCP entry."""
    default = home / ".config/agent-router"
    chosen = tmp_path / "chosen"
    plain = install.entry()
    assert install.reaches(plain, "claude-code") == install.reaches(plain, "codex") == default
    monkeypatch.setenv("AGENT_ROUTER_CONFIG_DIR", str(chosen))
    # Claude Code hands its whole environment on. Codex hands on a short list.
    assert install.reaches(plain, "claude-code") == chosen
    assert install.reaches(plain, "codex") == default
    for asks in (["AGENT_ROUTER_CONFIG_DIR"], [{"name": "AGENT_ROUTER_CONFIG_DIR"}]):
        assert install.reaches({**plain, "env_vars": asks}, "codex") == chosen
    assert install.reaches({**plain, "env_vars": ["OTHER"]}, "codex") == default
    # What the entry sets itself, and what it names, come first.
    own = {**plain, "env": {"AGENT_ROUTER_CONFIG_DIR": "/srv/own"}}
    assert install.reaches(own, "codex") == install.reaches(own, "claude-code") == Path("/srv/own")
    named = install.entry(config_dir="/srv/named")
    assert install.reaches({**named, "env": own["env"]}, "codex") == Path("/srv/named")
    # XDG_CONFIG_HOME is not on Codex's list either.
    monkeypatch.delenv("AGENT_ROUTER_CONFIG_DIR")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert install.reaches(plain, "claude-code") == tmp_path / "xdg/agent-router"
    assert install.reaches(plain, "codex") == default
    # A hook gets its client's environment whole, with both clients.
    hook = install.Hook(tmp_path / "hooks.json", "codex", "0.1.0", None, None)
    assert hook.reaches() == tmp_path / "xdg/agent-router"
    assert install.Hook(hook.path, "codex", "0.1.0", "/srv/named", None).reaches() == Path(
        "/srv/named"
    )


def test_an_entry_of_codex_asks_for_what_selects_an_installation(
    tmp_path: Path, home: Path
) -> None:
    """The reviewer's case: the environment-only installation, with Codex."""
    root = project(tmp_path)
    target = of(root, "codex")
    plain = '[mcp_servers.agent-router]\ncommand = "agent-router"\nargs = ["mcp", "serve"]\n'
    assert CODEX == {**WANTED, "env_vars": ["AGENT_ROUTER_CONFIG_DIR", "XDG_CONFIG_HOME"]}
    # An entry that names its installation needs nothing from the environment.
    named = install.entry(config_dir="/srv/agent-router")
    assert install.written("codex", named) == named
    assert install.written("claude-code", WANTED) == WANTED
    # The plain entry, as the client's own command or a colleague wrote it, is
    # installed. This command gives it its own form, with no force.
    target.path.parent.mkdir()
    target.path.write_text(plain)
    assert install.state(target, WANTED) == "installed"
    assert install.install(target, WANTED) == "installed"
    assert install.present(target) == CODEX and install.state(target, WANTED) == "installed"
    assert install.remove(target) == "installed"
    # What an earlier version of this command wrote is an earlier form of its own.
    target.path.parent.mkdir(exist_ok=True)
    target.path.write_text(plain)
    install.record_file().write_text(
        json.dumps({target.key: {"entry": WANTED, "created": True, "table": True}})
    )
    assert install.state(target, WANTED) == "outdated"
    assert install.install(target, WANTED) == "outdated"
    assert install.present(target) == CODEX
    assert install.remove(target) == "installed" and files(root) == {}
    # In the client's own file the plain entry is what its command writes.
    own = next(t for t in install.targets(root, ("codex",)) if not t.ours)
    own.path.parent.mkdir()
    own.path.write_text(plain)
    assert install.state(own, WANTED) == "installed"
    own.path.write_text(plain + 'env_vars = ["AGENT_ROUTER_CONFIG_DIR", "XDG_CONFIG_HOME"]\n')
    assert install.state(own, WANTED) == "installed"


def test_status_compares_where_a_hook_and_an_entry_really_ask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = project(tmp_path)
    here = ["--project", str(root)]
    chosen = tmp_path / "chosen"
    monkeypatch.setenv("AGENT_ROUTER_CONFIG_DIR", str(chosen))

    def hooked(client: str, path: Path, more: str = "") -> None:
        command = f"agent-router-hook --client {client} --bundle-version 0.1.0{more}"
        path.parent.mkdir(exist_ok=True)
        path.write_text(
            json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{"command": command}]}]}})
        )

    # Claude Code: the hook finds the installation in the environment, the entry
    # names the same one. That is one installation, and nothing to report.
    hooked("claude-code", root / ".claude/settings.json")
    assert ran(capsys, "install", *here, "--client", "claude-code", "--dir", str(chosen))[0] == 0
    status, out, err = ran(capsys, "status", *here, "--client", "claude-code", "--dir", str(chosen))
    assert (status, err) == (0, "") and "could not be followed" not in out
    # And the other way round: named to the hook, found by the entry.
    hooked(
        "claude-code", root / ".claude/settings.json", f" --config-dir {shlex.quote(str(chosen))}"
    )
    assert ran(capsys, "install", *here, "--client", "claude-code")[0] == 0
    status, out, err = ran(capsys, "status", *here, "--client", "claude-code")
    assert (status, err) == (0, "") and "could not be followed" not in out

    # Codex: an entry as `codex mcp add` writes it stays at the default installation,
    # because Codex does not hand the variable on to it.
    hooked("codex", root / ".codex/hooks.json")
    config = root / ".codex/config.toml"
    config.write_text(
        '[mcp_servers.agent-router]\ncommand = "agent-router"\nargs = ["mcp", "serve"]\n'
    )
    status, out, err = ran(capsys, "status", *here, "--client", "codex")
    assert (status, err) == (2, "")
    assert out.splitlines()[0].endswith(": installed" + UNTRUSTED)
    (line,) = [line for line in out.splitlines() if " hook " in line]
    assert f"hands tasks to {chosen}, and the MCP entry follows runs of" in line
    assert "codex does not hand AGENT_ROUTER_CONFIG_DIR on to an MCP entry" in line
    assert "--dir" in line and "env_vars" in line
    # The entry this command writes asks for the variable: one installation again.
    assert ran(capsys, "install", *here, "--client", "codex")[0] == 0
    assert 'env_vars = ["AGENT_ROUTER_CONFIG_DIR", "XDG_CONFIG_HOME"]\n' in config.read_text()
    status, out, err = ran(capsys, "status", *here, "--client", "codex")
    assert (status, err) == (0, "") and "could not be followed" not in out
    # So is the entry that names it.
    assert ran(capsys, "install", *here, "--client", "codex", "--dir", str(chosen))[0] == 0
    assert "env_vars" not in config.read_text()
    status, out, err = ran(capsys, "status", *here, "--client", "codex", "--dir", str(chosen))
    assert (status, err) == (0, "") and "could not be followed" not in out

    # The hook and the tool that hands a task over are two ways, not one beside the other.
    assert (
        ran(capsys, "install", *here, "--client", "codex", "--dir", str(chosen), "--submit")[0] == 0
    )
    status, out, err = ran(
        capsys, "status", *here, "--client", "codex", "--dir", str(chosen), "--submit"
    )
    assert (status, err) == (2, "")
    assert "also offers task_submit (--submit), which is for a client without this hook" in out
    (root / ".codex/hooks.json").unlink()
    status, out, err = ran(
        capsys, "status", *here, "--client", "codex", "--dir", str(chosen), "--submit"
    )
    assert (status, err) == (0, "") and "task_submit" not in out


def hooked(root: Path, client: str, more: str = "") -> None:
    """A hook entry of a project, as ai-rulez generates it for a client."""
    path = root / (".claude/settings.json" if client == "claude-code" else ".codex/hooks.json")
    command = f"agent-router-hook --client {client} --bundle-version 0.1.0{more}"
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{"command": command}]}]}})
    )


def test_status_compares_the_sockets_and_not_only_the_installations(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reviewer's case: one installation named on both sides, and an entry with its own HOME.

    The socket is looked for below the home directory. A front end that is
    started with another one asks where no supervisor listens.
    """
    from agent_router.interface import wire

    root = project(tmp_path)
    here = ["--project", str(root)]
    chosen = tmp_path / "chosen"
    elsewhere = tmp_path / "elsewhere"
    named = install.entry(config_dir=str(chosen))

    def write(target: Target, home_of_its_own: Path | str | None) -> dict[str, Any]:
        """The entry as somebody would write it by hand, with a home of its own or without."""
        own = (
            dict(named)
            if home_of_its_own is None
            else {**named, "env": {"HOME": str(home_of_its_own)}}
        )
        if target.toml:
            text = install._block(named)
            if home_of_its_own is not None:
                text += (
                    f"\n[mcp_servers.agent-router.env]\nHOME = {json.dumps(str(home_of_its_own))}\n"
                )
            target.path.parent.mkdir(exist_ok=True)
            target.path.write_text(text)
        else:
            target.path.write_text(json.dumps({"mcpServers": {"agent-router": own}}))
        assert install.present(target) == own
        return own

    for client in install.CLIENTS:
        target = of(root, client)
        hooked(root, client, f" --config-dir {shlex.quote(str(chosen))}")
        write(target, None)
        status, out, err = ran(capsys, "status", *here, "--client", client, "--dir", str(chosen))
        assert (status, err) == (0, "") and "could not be followed" not in out
        # Somebody gives the entry a home of its own.
        own = write(target, elsewhere)
        assert (
            install.reaches(own, client)
            == install.Hook(target.path, client, "0.1.0", str(chosen), None).reaches()
        )
        assert install.listens(own, client) == wire.socket_of(chosen, home=elsewhere)
        assert install.listens(named, client) == wire.socket_of(chosen)
        status, out, err = ran(capsys, "status", *here, "--client", client, "--dir", str(chosen))
        assert (status, err) == (2, "")
        (line,) = [line for line in out.splitlines() if " hook " in line]
        assert (
            f"started with HOME={shlex.quote(str(elsewhere))}, asks for the same installation at"
            in line
        )
        assert str(wire.socket_of(chosen, home=elsewhere)) in line
        assert str(wire.socket_of(chosen)) in line and "could not be followed" in line
        # A home that is the client's own is no other place.
        write(target, home)
        status, out, err = ran(capsys, "status", *here, "--client", client, "--dir", str(chosen))
        assert "could not be followed" not in out
        # Nor is another name of that directory: it is the place that counts.
        alias = tmp_path / f"alias-{client}"
        alias.symlink_to(home)
        own = write(target, alias)
        assert install.listens(own, client) != wire.socket_of(chosen)
        assert install.at(install.listens(own, client)) == install.at(wire.socket_of(chosen))
        status, out, err = ran(capsys, "status", *here, "--client", client, "--dir", str(chosen))
        assert (status, err) == (0, "") and "could not be followed" not in out
        # An empty HOME is a home too: the root directory, as the front end reads it.
        own = write(target, "")
        below_root = Path("/.local/state/agent-router/run")
        assert install.listens(own, client).parent.parent == below_root
        assert install.listens(own, client) == wire.socket_of(chosen, home="")
        status, out, err = ran(capsys, "status", *here, "--client", client, "--dir", str(chosen))
        assert (status, err) == (2, "")
        (line,) = [line for line in out.splitlines() if " hook " in line]
        assert "started with HOME=''" in line and f"at {below_root}/" in line


@pytest.mark.parametrize("client", install.CLIENTS)
def test_an_entry_its_client_refuses_is_reported_whoever_wrote_it(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str], client: str
) -> None:
    """The reviewer's case: ``env = false``, in an entry this command did not write."""
    root = project(tmp_path)
    here = ["--project", str(root), "--client", client]
    target = of(root, client)
    hooked(root, client)
    for value, toml, why in (
        (False, "env = false", "env is not a table of names and values"),
        ([], "env = []", "env is not a table of names and values"),
        ({"A": 1}, "env = { A = 1 }", "env is not a table of names and values"),
    ):
        if target.toml:
            target.path.write_text(
                f'[mcp_servers.agent-router]\ncommand = "agent-router"\nargs = ["mcp", "serve"]\n'
                f"{toml}\n"
            )
        else:
            target.path.write_text(
                json.dumps({"mcpServers": {"agent-router": {**WANTED, "env": value}}})
            )
        assert install.unusable(install.present(target) or {}, client) == why
        status, out, err = ran(capsys, "status", *here)
        assert (status, err) == (2, "")
        first = out.splitlines()[0]
        assert "not written by this command" in first
        note = UNTRUSTED if client == "codex" else ""
        assert first.endswith(f"; NOT USABLE ({why}): {client} refuses the entry{note}")
        # An entry that starts nothing is not one a run could be followed through.
        assert "could not be followed" not in out and "task_submit" not in out
    # What is read as usable: the entries of both forms, and another kind of server.
    assert install.unusable(WANTED, client) is None
    assert install.unusable(install.written(client, WANTED), client) is None
    assert install.unusable({"type": "http", "url": "http://127.0.0.1:1/mcp"}, client) is None
    assert install.unusable({"command": 7}, client) == "command is not a program's name"
    assert (
        install.unusable({**WANTED, "args": "mcp serve"}, client) == "args is not a list of words"
    )
    names = install.unusable({**WANTED, "env_vars": "HOME"}, client)
    assert names == ("env_vars is not a list of names" if client == "codex" else None)
    # No server at all: nothing to start and nowhere to connect to.
    nothing = "it names neither a command nor a url"
    assert install.unusable({"args": ["mcp", "serve"]}, client) == nothing


@pytest.mark.parametrize("client", install.CLIENTS)
def test_a_front_end_started_with_words_it_refuses_is_one_that_serves_nothing(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str], client: str
) -> None:
    """Its client takes the entry and starts the program, and the program ends."""
    root = project(tmp_path)
    here = ["--project", str(root), "--client", client]
    target = of(root, client)
    hooked(root, client)
    refuses = "the router's front end refuses this command line"
    other = "this command line does not start the router's front end"
    for args, why in (
        (["mcp", "serve", "--no-such-option", "--submit"], refuses),
        (["mcp", "serve", "--submit", "--sub"], refuses),
        (["mcp", "serve", "--dir"], refuses),
        # The program itself, told something else than to serve.
        (["mcp", "serv", "--submit"], other),
        (["--help", "mcp", "serve", "--submit"], other),
        (["contracts", "check"], other),
        ([], other),
    ):
        if target.toml:
            target.path.write_text(
                f'[mcp_servers.agent-router]\ncommand = "agent-router"\nargs = {json.dumps(args)}\n'
            )
        else:
            target.path.write_text(
                json.dumps({"mcpServers": {"agent-router": {**WANTED, "args": args}}})
            )
        found = install.present(target) or {}
        # The entry is one its client reads. What it starts is what serves nothing.
        assert install.unusable(found, client) is None
        assert install.misstarted(found) is not None and not install.offers_submit(found)
        status, out, err = ran(capsys, "status", *here)
        assert (status, err) == (2, "")
        first = out.splitlines()[0]
        assert f"; NOT USABLE ({why}" in first, args
        assert "started this way it serves nothing)" in first
        assert f"{client} refuses the entry" not in first
        # It offers no tool, the one that starts tasks included, and is followed nowhere.
        assert "task_submit" not in out and "could not be followed" not in out


NO_TIME = "is not a time Codex can wait for (seconds, zero or more)"
NO_MILLISECONDS = "is not a whole number of milliseconds, zero or more"
NO_HELPER = "http_headers_helper is not a command (a text that is not empty)"
#: Said as what Codex refuses from 0.174.0 on: 0.173.0 ignores the variables.
NO_NAMES = "http_headers_helper_env_vars is not a list of names, from Codex 0.174.0 on"
NO_HELPER_FOR_NAMES = (
    "http_headers_helper_env_vars needs a url and an http_headers_helper that is a whole path, "
    "from Codex 0.174.0 on"
)


def test_what_codex_refuses_in_an_entry_is_what_status_refuses(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reviewer's cases, each refused by ``codex mcp get`` 0.172.0 with its whole configuration.

    Checked against that program: the forms it reads, and the ones it does not.
    """
    url = {"url": "https://mcp.example.com/mcp"}
    helped = {**url, "http_headers_helper": "/usr/local/bin/headers"}
    for entry, why in (
        ({"args": ["mcp", "serve"]}, "it names neither a command nor a url"),
        ({**WANTED, **url}, "it names a command and a url"),
        ({**url, "args": ["x"]}, "args is for a command, and the entry names a url"),
        ({**url, "env": {"A": "b"}}, "env is for a command, and the entry names a url"),
        ({**WANTED, "enabled": "false"}, "enabled is not true or false"),
        ({**WANTED, "enabled": 0}, "enabled is not true or false"),
        ({**WANTED, "required": "yes"}, "required is not true or false"),
        ({**WANTED, "cwd": 5}, "cwd is not a directory's name"),
        (
            {**WANTED, "env_vars": [{"name": "A", "default": "x"}]},
            "env_vars is not a list of names",
        ),
        ({**WANTED, "env_vars": [{"source": "local"}]}, "env_vars is not a list of names"),
        (
            {**WANTED, "env_vars": [{"name": "A", "source": "nowhere"}]},
            "env_vars is not a list of names",
        ),
        ({**WANTED, "env_vars": [1]}, "env_vars is not a list of names"),
        ({"url": 7}, "url is not an address"),
        ({**url, "bearer_token_env_var": 5}, "bearer_token_env_var is not a variable's name"),
        (url, None),
        ({**url, "bearer_token_env_var": "TOKEN"}, None),
        ({**url, "http_headers": {"a": "b"}, "env_http_headers": {"a": "B"}}, None),
        ({**url, "http_headers_helper": "helper"}, None),
        # A field of the other kind of server is refused by its name, whatever it holds.
        (
            {**WANTED, "bearer_token_env_var": "TOKEN"},
            "bearer_token_env_var is for a url, and the entry names a command",
        ),
        (
            {**WANTED, "http_headers": {"a": "b"}},
            "http_headers is for a url, and the entry names a command",
        ),
        (
            {**WANTED, "env_http_headers": {"a": "B"}},
            "env_http_headers is for a url, and the entry names a command",
        ),
        (
            {**WANTED, "http_headers_helper": "helper"},
            "http_headers_helper is for a url, and the entry names a command",
        ),
        ({**url, "env_vars": ["A"]}, "env_vars is for a command, and the entry names a url"),
        ({**url, "cwd": "/srv"}, "cwd is for a command, and the entry names a url"),
        ({**WANTED, "bearer_token": "x"}, "bearer_token is a field Codex takes in no entry"),
        ({**url, "bearer_token": "x"}, "bearer_token is a field Codex takes in no entry"),
        ({**url, "http_headers": 7}, "http_headers is not a table of names and values"),
        (
            {**url, "env_http_headers": {"a": 7}},
            "env_http_headers is not a table of names and values",
        ),
        ({**WANTED, "startup_timeout_sec": "x"}, "startup_timeout_sec is not a number"),
        ({**WANTED, "tool_timeout_sec": True}, "tool_timeout_sec is not a number"),
        # The reviewer's cases: a time Codex cannot make a duration of, and a
        # helper that is not a command.
        ({**WANTED, "tool_timeout_sec": -1}, f"tool_timeout_sec {NO_TIME}"),
        ({**url, "tool_timeout_sec": -0.5}, f"tool_timeout_sec {NO_TIME}"),
        ({**WANTED, "startup_timeout_sec": float("inf")}, f"startup_timeout_sec {NO_TIME}"),
        ({**WANTED, "startup_timeout_sec": float("nan")}, f"startup_timeout_sec {NO_TIME}"),
        ({**WANTED, "tool_timeout_sec": 1.9e19}, f"tool_timeout_sec {NO_TIME}"),
        ({**WANTED, "tool_timeout_sec": 0, "startup_timeout_sec": 1.8e19}, None),
        ({**WANTED, "tool_timeout_sec": 0.5, "startup_timeout_sec": -0.0}, None),
        ({**WANTED, "startup_timeout_ms": -1}, f"startup_timeout_ms {NO_MILLISECONDS}"),
        ({**WANTED, "startup_timeout_ms": 1.5}, f"startup_timeout_ms {NO_MILLISECONDS}"),
        ({**WANTED, "startup_timeout_ms": "5"}, f"startup_timeout_ms {NO_MILLISECONDS}"),
        ({**WANTED, "startup_timeout_ms": True}, f"startup_timeout_ms {NO_MILLISECONDS}"),
        ({**url, "startup_timeout_ms": 5, "startup_timeout_sec": 2}, None),
        # The reviewer's case: written as a whole number, a time is one of
        # TOML's whole numbers, which end below 2**63.
        ({**WANTED, "startup_timeout_ms": 2**63}, f"startup_timeout_ms {NO_MILLISECONDS}"),
        ({**WANTED, "startup_timeout_sec": 2**63}, f"startup_timeout_sec {NO_TIME}"),
        ({**WANTED, "tool_timeout_sec": 10**400}, f"tool_timeout_sec {NO_TIME}"),
        ({**WANTED, "startup_timeout_ms": 2**63 - 1, "tool_timeout_sec": 2**63 - 1}, None),
        ({**WANTED, "startup_timeout_sec": 2.0**63}, None),
        ({**url, "http_headers_helper": {"a": "b"}}, NO_HELPER),
        ({**url, "http_headers_helper": 7}, NO_HELPER),
        ({**url, "http_headers_helper": ["a"]}, NO_HELPER),
        ({**url, "http_headers_helper": ""}, NO_HELPER),
        ({**url, "http_headers_helper": " "}, NO_HELPER),
        # Codex 0.174.0 hands the helper the variables named beside it, and refuses
        # names it cannot hand and names without a helper by its whole path.
        ({**helped, "http_headers_helper_env_vars": ["A", "b-1", "1 B"]}, None),
        ({**helped, "http_headers_helper_env_vars": []}, None),
        ({**url, "http_headers_helper_env_vars": []}, None),
        ({**WANTED, "http_headers_helper_env_vars": []}, None),
        ({**helped, "http_headers_helper_env_vars": "A"}, NO_NAMES),
        ({**helped, "http_headers_helper_env_vars": [7]}, NO_NAMES),
        ({**helped, "http_headers_helper_env_vars": [""]}, NO_NAMES),
        ({**helped, "http_headers_helper_env_vars": ["A=B"]}, NO_NAMES),
        ({**helped, "http_headers_helper_env_vars": ["A\0B"]}, NO_NAMES),
        ({**url, "http_headers_helper_env_vars": ["A"]}, NO_HELPER_FOR_NAMES),
        (
            {**url, "http_headers_helper": "headers", "http_headers_helper_env_vars": ["A"]},
            NO_HELPER_FOR_NAMES,
        ),
        ({**WANTED, "http_headers_helper_env_vars": ["A"]}, NO_HELPER_FOR_NAMES),
        ({**WANTED, "enabled_tools": "x"}, "enabled_tools is not a list of words"),
        ({**WANTED, "disabled_tools": [7]}, "disabled_tools is not a list of words"),
        # Codex goes by the command or the url. A type is a key it does not read.
        ({**WANTED, "type": "http"}, None),
        ({**url, "type": "stdio"}, None),
        ({**url, "enabled": False}, None),
        ({**WANTED, "enabled": False, "required": True, "cwd": "/srv"}, None),
        ({**WANTED, "env_vars": ["A", {"name": "B"}, {"name": "C", "source": "remote"}]}, None),
        ({**WANTED, "startup_timeout_sec": 20, "anything_else": 1}, None),
    ):
        assert install.unusable(entry, "codex") == why, entry
    assert install.remote(url, "codex") and not install.remote(WANTED, "codex")
    assert install.remote({**url, "type": "stdio"}, "codex")
    assert not install.remote({**WANTED, "type": "http"}, "codex")
    # Claude Code has none of these fields, and they are not judged for it.
    assert install.unusable({**WANTED, "enabled": "false", "cwd": 5}, "claude-code") is None
    # The reviewer's cases. Claude Code goes by the type and by nothing else:
    # each of these is what ``claude mcp get`` 2.1.335 finds a server in, or none.
    no_type = "it names a url and its type is not http, sse or ws"
    not_one = "its type is none Claude Code starts (stdio, http, sse, ws)"
    for entry, why, at_an_address in (
        (WANTED, None, False),
        ({**WANTED, "type": "stdio"}, None, False),
        ({**WANTED, **url}, None, False),
        ({**WANTED, **url, "type": "stdio"}, None, False),
        ({**url, "type": "http"}, None, True),
        ({**url, "type": "sse"}, None, True),
        ({"url": "ws://127.0.0.1:1/mcp", "type": "ws"}, None, True),
        ({**WANTED, **url, "type": "http"}, None, True),
        (url, no_type, False),
        ({**url, "type": "stdio"}, no_type, False),
        ({"url": 7}, no_type, False),
        ({"url": 7, "type": "http"}, "url is not an address", True),
        ({**WANTED, "type": "http"}, "its type is http and it names no url", True),
        ({**WANTED, "type": "sse"}, "its type is sse and it names no url", True),
        ({**WANTED, "type": "bogus"}, not_one, False),
        ({**WANTED, "type": 7}, not_one, False),
        ({}, "it names neither a command nor a url", False),
        ({"type": "stdio"}, "it names neither a command nor a url", False),
    ):
        assert install.unusable(entry, "claude-code") == why, entry
        assert install.remote(entry, "claude-code") is at_an_address, entry
    # The three the review named, in the user's own file, which this command did not write.
    root = project(tmp_path)
    hooked(root, "codex")
    (home / ".codex").mkdir()
    for toml, why in (
        ('args = ["mcp", "serve"]', "it names neither a command nor a url"),
        (
            'command = "agent-router"\nenv_vars = [{ name = "A", default = "x" }]',
            "env_vars is not a list of names",
        ),
        ('command = "agent-router"\nenabled = "false"', "enabled is not true or false"),
    ):
        (home / ".codex/config.toml").write_text(f"[mcp_servers.agent-router]\n{toml}\n")
        status, out, err = ran(capsys, "status", "--project", str(root), "--client", "codex")
        assert (status, err) == (2, "")
        (line,) = [line for line in out.splitlines() if " user " in line]
        assert line.endswith(f"; NOT USABLE ({why}): codex refuses the entry")
    # The reviewer's cases. An address that is a number is refused like the rest.
    (home / ".codex/config.toml").write_text("[mcp_servers.agent-router]\nurl = 7\n")
    status, out, err = ran(capsys, "status", "--project", str(root), "--client", "codex")
    assert status == 2 and "NOT USABLE (url is not an address): codex refuses the entry" in out
    # A helper that is no command, and a time that is none: the whole
    # configuration fails in Codex for each, so status does not pass them.
    at = 'url = "https://mcp.example.com/mcp"'
    for toml, why in (
        (f'{at}\nhttp_headers_helper = {{ a = "b" }}', NO_HELPER),
        (f"{at}\nhttp_headers_helper = 7", NO_HELPER),
        (f'{at}\nhttp_headers_helper_env_vars = ["A"]', NO_HELPER_FOR_NAMES),
        ('command = "agent-router"\ntool_timeout_sec = -1', f"tool_timeout_sec {NO_TIME}"),
    ):
        (home / ".codex/config.toml").write_text(f"[mcp_servers.agent-router]\n{toml}\n")
        status, out, err = ran(capsys, "status", "--project", str(root), "--client", "codex")
        assert status == 2 and f"NOT USABLE ({why}): codex refuses the entry" in out, toml
        # A rule of a later release is said as its, on the verdict too: 0.173.0 takes it.
        since = " from 0.174.0 on" if why == NO_HELPER_FOR_NAMES else ""
        assert f"NOT USABLE ({why}): codex refuses the entry{since}\n" in out, toml
    (home / ".codex/config.toml").write_text(
        f'[mcp_servers.agent-router]\n{at}\nhttp_headers_helper = "helper"\n'
    )
    status, out, err = ran(capsys, "status", "--project", str(root), "--client", "codex")
    assert status == 0 and "NOT USABLE" not in out
    # The reviewer's case: a number Codex's reader does not hold. Codex loads
    # none of a configuration with one, whatever table it is in, and Python
    # reads it as if nothing were wrong (each checked with ``codex mcp get``).
    entry = f"[mcp_servers.agent-router]\n{at}\n"
    for toml in (
        f"{entry}startup_timeout_ms = 9223372036854775808\n",
        f"{entry}startup_timeout_sec = 9223372036854775808\n",
        f"{entry}tool_timeout_sec = 0xffffffffffffffff\n",
        f"{entry}\n[other]\nnumber = -9223372036854775809\n",
        f"{entry}\n[other]\nnumbers = [1, 99999999999999999999]\n",
        f'{entry}\n[mcp_servers.other]\ncommand = "x"\nstartup_timeout_ms = 9223372036854775808\n',
        f"{entry}\n[other]\nnumber = 1e400\n",
    ):
        (home / ".codex/config.toml").write_text(toml)
        status, out, err = ran(capsys, "status", "--project", str(root), "--client", "codex")
        assert status == 1, toml
        assert (
            f"FAIL {home / '.codex/config.toml'} cannot be read as its client reads it: it holds a "
        ) in err, toml
        assert not install.trusted_by_codex(root)
    for toml in (
        f"{entry}startup_timeout_ms = 9223372036854775807\n",
        f"{entry}startup_timeout_sec = 9223372036854775807\n",
        f"{entry}tool_timeout_sec = 9223372036854775808.0\n",
        f"{entry}tool_timeout_sec = 0x7fffffffffffffff\n",
        f"{entry}\n[other]\nnumber = -9223372036854775808\n",
    ):
        (home / ".codex/config.toml").write_text(toml)
        status, out, err = ran(capsys, "status", "--project", str(root), "--client", "codex")
        assert (status, err) == (0, "") and "NOT USABLE" not in out, toml
    # The reviewer's case: the numbers are looked for without recursion, so a
    # file the reader has parsed is read however deep it is, and a file the
    # reader gives up on is one that cannot be read, said as any other.
    deep: Any = 2**63
    shallow: Any = 2**63 - 1
    for _ in range(100_000):
        deep, shallow = [deep], {"a": [shallow]}
    assert install._beyond_toml(deep) and not install._beyond_toml(shallow)
    (home / ".codex/config.toml").write_text(f"{entry}\n[other]\na = {'[' * 5000}1{']' * 5000}\n")
    with pytest.raises(ValueError, match="nested deeper"):
        install.codex_toml((home / ".codex/config.toml").read_text())
    status, out, err = ran(capsys, "status", "--project", str(root), "--client", "codex")
    assert status == 1 and "cannot be read as its client reads it" in err
    assert not install.trusted_by_codex(root)
    # Another kind of server under the name is somebody's, and a valid one. Codex
    # connects to it and starts nothing: no socket of this machine is its, so it is
    # compared with no hook, whichever installation the hook selects.
    hooked(root, "codex", f" --config-dir {shlex.quote(str(tmp_path / 'chosen'))}")
    (home / ".codex/config.toml").write_text(
        '[mcp_servers.agent-router]\nurl = "https://mcp.example.com/mcp"\n'
    )
    status, out, err = ran(capsys, "status", "--project", str(root), "--client", "codex")
    assert (status, err) == (0, "") and "NOT USABLE" not in out
    assert "could not be followed" not in out
    (line,) = [line for line in out.splitlines() if " user " in line]
    assert line.endswith(
        "; a server at an address, which codex connects to and does not start: it is not "
        "compared with the hook"
    )
    # The same for Claude Code.
    hooked(root, "claude-code", f" --config-dir {shlex.quote(str(tmp_path / 'chosen'))}")
    (home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"agent-router": {"type": "http", **url}}})
    )
    status, out, err = ran(capsys, "status", "--project", str(root), "--client", "claude-code")
    assert (status, err) == (0, "") and "it is not compared with the hook" in out
    for entry, why in (
        ({"url": 7, "type": "http"}, "url is not an address"),
        # The reviewer's cases: an address with no type, or with the type of a
        # program. Claude Code finds no server in either.
        (url, no_type),
        ({**url, "type": "stdio"}, no_type),
    ):
        (home / ".claude.json").write_text(json.dumps({"mcpServers": {"agent-router": entry}}))
        status, out, err = ran(capsys, "status", "--project", str(root), "--client", "claude-code")
        assert status == 2 and f"NOT USABLE ({why})" in out, entry
        assert "it is not compared with the hook" not in out
    # And Codex's: a program's entry with a field of a server at an address,
    # where the hook and the entry name the same installation.
    hooked(root, "codex", f" --config-dir {shlex.quote(str(tmp_path / 'chosen'))}")
    (home / ".codex/config.toml").write_text(
        '[mcp_servers.agent-router]\ncommand = "agent-router"\n'
        f'args = ["mcp", "serve", "--dir", "{tmp_path / "chosen"}"]\n'
        'bearer_token_env_var = "TOKEN"\n'
    )
    status, out, err = ran(capsys, "status", "--project", str(root), "--client", "codex")
    assert status == 2 and (
        "NOT USABLE (bearer_token_env_var is for a url, and the entry names a command): "
        "codex refuses the entry" in out
    )


def test_status_goes_by_the_server_codex_makes_of_its_files(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reviewer's case: the user's entry offers task_submit, and the project's stands in for it.

    Codex 0.172.0 has one server of a name. In a project it trusts it lays the
    project's entry over the user's, key by key (``codex mcp get`` shows the
    result). In one it does not trust, the project's file is not read.
    """
    root = project(tmp_path)
    here = ["--project", str(root), "--client", "codex"]
    chosen = tmp_path / "chosen"
    hooked(root, "codex", f" --config-dir {shlex.quote(str(chosen))}")
    theirs = home / ".codex/config.toml"
    ours = root / ".codex/config.toml"

    def entry(*more: str, command: bool = True) -> str:
        words = json.dumps(["mcp", "serve", "--dir", str(chosen), *more])
        named = 'command = "agent-router"\n' if command else ""
        return f"[mcp_servers.agent-router]\n{named}args = {words}\n"

    def status() -> tuple[int, str, str]:
        code, out, err = ran(capsys, "status", *here)
        assert err == ""
        lines = out.splitlines()
        (project_line,) = [line for line in lines if " project " in line]
        (user_line,) = [line for line in lines if " user " in line]
        return code, project_line, user_line + "\n" + out

    (home / ".codex").mkdir()
    theirs.write_text(entry("--submit"))
    ours.write_text(entry())
    # Not trusted: the user's entry is what runs, and the project's is what will.
    code, project_line, rest = status()
    assert code == 2 and project_line.endswith(UNTRUSTED)
    assert "also offers task_submit" in rest
    assert not install.trusted_by_codex(root)
    # Trusted: one server, and it is the project's entry laid over the user's.
    trust(home, root)
    assert install.trusted_by_codex(root)
    code, project_line, rest = status()
    assert code == 0 and "codex reads it once" not in project_line
    assert "here the project's entry is laid over it" in rest.splitlines()[0]
    assert "task_submit" not in rest and "could not be followed" not in rest
    # The project's entry switches the server off, whatever the user's says.
    kept = theirs.read_text()
    ours.write_text(entry() + "enabled = false\n")
    code, project_line, rest = status()
    assert code == 0 and project_line.endswith("; disabled: codex does not start it")
    assert "task_submit" not in rest
    # The other way round: the project's entry is the one that offers the tool.
    ours.write_text(entry("--submit"))
    theirs.write_text(entry() + kept[kept.index("\n[projects.") :])
    code, project_line, rest = status()
    assert code == 2 and "also offers task_submit" in rest
    # Key by key: the project names only the words, and the program is the user's.
    ours.write_text(entry(command=False))
    read = install.as_read(
        root, "codex", {target: install.present(target) for target in install.targets(root)}
    )
    made = read[of(root, "codex")].entry
    assert made["command"] == "agent-router" and "--submit" not in made["args"]
    code, project_line, rest = status()
    assert code == 0 and "NOT USABLE" not in rest
    # The reviewer's cases: a part of the user's entry that Codex never reads alone
    # here is no fault of the server it starts. The user's file has only the words...
    trusted = kept[kept.index("\n[projects.") :]
    ours.write_text(entry())
    theirs.write_text(entry("--submit", command=False) + trusted)
    code, project_line, rest = status()
    assert code == 0 and "NOT USABLE" not in rest and "task_submit" not in rest
    # ...or a value the project's entry replaces with one Codex reads.
    theirs.write_text(entry() + 'enabled = "yes"\n' + trusted)
    ours.write_text(entry() + "enabled = true\n")
    code, project_line, rest = status()
    assert code == 0 and "NOT USABLE" not in rest
    assert "here the project's entry is laid over it" in rest.splitlines()[0]
    # A value the project's entry leaves standing is the server's, and it is refused.
    ours.write_text(entry())
    code, project_line, rest = status()
    assert code == 2 and project_line.endswith(
        "; NOT USABLE (enabled is not true or false): codex refuses the entry"
    )
    assert "NOT USABLE" not in rest.splitlines()[0]
    # Where the project is not trusted, the user's entry is read alone, and judged alone.
    theirs.write_text(entry() + 'enabled = "yes"\n')
    ours.write_text(entry() + "enabled = true\n")
    code, project_line, rest = status()
    assert code == 2 and "NOT USABLE (enabled is not true or false)" in rest.splitlines()[0]
    assert "NOT USABLE" not in project_line
    theirs.write_text(entry() + trusted)
    ours.write_text(entry(command=False))
    # As `codex mcp get --json` showed it: a table is laid into a table, a list replaces
    # a list, and what the project does not mention stays the user's.
    below = {
        "command": "agent-router",
        "args": ["mcp"],
        "enabled": False,
        "env_vars": ["U1"],
        "env": {"A": "1", "SHARED": "user"},
    }
    above = {
        "args": ["mcp", "serve"],
        "env_vars": ["P1"],
        "env": {"B": "2", "SHARED": "project"},
    }
    user_target, project_target = (
        next(target for target in install.targets(root, ("codex",)) if target.ours is ours_)
        for ours_ in (False, True)
    )
    both = install.as_read(root, "codex", {user_target: below, project_target: above})
    assert both[project_target].entry == {
        "command": "agent-router",
        "args": ["mcp", "serve"],
        "enabled": False,
        "env_vars": ["P1"],
        "env": {"A": "1", "B": "2", "SHARED": "project"},
    }
    assert both[project_target].counts and not both[user_target].counts
    assert both[user_target].entry == below
    # Without the user's entry below it, the same file is no server.
    theirs.write_text(kept[kept.index("\n[projects.") :])
    code, project_line, rest = status()
    assert code == 2 and "NOT USABLE (it names neither a command nor a url)" in project_line


def test_codex_trusts_a_directory_or_the_repository_it_lies_in(tmp_path: Path, home: Path) -> None:
    """As ``codex mcp get`` 0.172.0 showed it: the directory itself, or its repository's root."""
    main = project(tmp_path, "main")
    (main / ".git").mkdir()
    (main / "deep/er").mkdir(parents=True)
    plain = project(tmp_path, "plain")
    (plain / "sub").mkdir()
    tree = project(tmp_path, "tree")
    (main / ".git/worktrees/tree").mkdir(parents=True)
    (tree / ".git").write_text(f"gitdir: {main}/.git/worktrees/tree\n")
    alias = tmp_path / "alias"
    alias.symlink_to(main)
    assert not install.trusted_by_codex(main)
    trust(home, main)
    trust(home, plain)
    for directory in (main, main / "deep/er", tree, alias, plain):
        assert install.trusted_by_codex(directory), directory
    # Outside a repository only the directory itself was answered for.
    assert not install.trusted_by_codex(plain / "sub")
    assert not install.trusted_by_codex(tmp_path)
    # A person who answered no is not asked through the repository.
    trust(home, main / "deep", "untrusted")
    assert not install.trusted_by_codex(main / "deep")
    assert install.trusted_by_codex(main / "deep/er")
    # The reviewer's case: a record of the directory that says nothing of trust
    # leaves it to the repository's.
    with (home / ".codex/config.toml").open("a") as file:
        file.write(f"\n[projects.{json.dumps(str(main / 'deep/er'))}]\n")
        file.write(f"\n[projects.{json.dumps(str(plain / 'sub'))}]\nsomething = 1\n")
    assert install.trusted_by_codex(main / "deep/er")
    assert not install.trusted_by_codex(plain / "sub")
    # And what is said of the directory goes before what is said of the repository.
    other = project(tmp_path, "other")
    (other / ".git").mkdir()
    (other / "open").mkdir()
    trust(home, other, "untrusted")
    trust(home, other / "open")
    assert install.trusted_by_codex(other / "open") and not install.trusted_by_codex(other)
    (home / ".codex/config.toml").write_text("not = [toml")
    assert not install.trusted_by_codex(main)


def test_an_entry_codex_does_not_start_counts_for_nothing(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reviewer's case: a disabled entry with --submit, beside a hook."""
    root = project(tmp_path)
    here = ["--project", str(root), "--client", "codex"]
    hooked(root, "codex")
    (home / ".codex").mkdir()
    entry = (
        '[mcp_servers.agent-router]\ncommand = "agent-router"\n'
        'args = ["mcp", "serve", "--dir", "/srv/another", "--submit"]\n'
    )
    (home / ".codex/config.toml").write_text(entry + "enabled = false\n")
    status, out, err = ran(capsys, "status", *here)
    assert (status, err) == (0, "")
    (line,) = [line for line in out.splitlines() if " user " in line]
    assert line.endswith("; disabled: codex does not start it")
    assert "task_submit" not in out and "could not be followed" not in out
    # Enabled, the same entry is both things status warns about.
    for enabled in ("", "enabled = true\n"):
        (home / ".codex/config.toml").write_text(entry + enabled)
        status, out, err = ran(capsys, "status", *here)
        assert (status, err) == (2, "")
        assert "also offers task_submit" in out and "could not be followed" in out
    assert not install.disabled({**WANTED, "enabled": False}, "claude-code")


def test_an_entry_this_command_wrote_and_somebody_changed_is_theirs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reviewer's case: the line that asks for the variables, taken out by hand."""
    root = project(tmp_path)
    here = ["--project", str(root), "--client", "codex"]
    target = of(root, "codex")
    install.install(target, WANTED)
    text = target.path.read_text()
    edited = text.replace('env_vars = ["AGENT_ROUTER_CONFIG_DIR", "XDG_CONFIG_HOME"]\n', "")
    assert edited != text
    target.path.write_text(edited)
    # It is the plain entry now, which starts the same server. But this
    # command wrote the other form here, so the change is somebody's own.
    assert install.state(target, WANTED) == "drifted"
    status, out, err = ran(capsys, "status", *here)
    assert status == 2 and "changed since it was installed" in out.splitlines()[0]
    with pytest.raises(InstallError, match="was changed since"):
        install.install(target, WANTED)
    assert target.path.read_text() == edited
    with pytest.raises(InstallError, match="was changed since"):
        install.remove(target)
    assert install.install(target, WANTED, force=True) == "drifted"
    assert target.path.read_text() == text


def test_one_command_at_a_time_works_on_a_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's case: a second command while a replacement is between its two moves.

    It would take the old bundle that lies moved aside for one that a killed
    command left, and move it back under the replacement's feet.
    """
    root = project(tmp_path)
    to = root / "vendor/autoroute-client"
    install.place(to, within=root)
    (to / "README.md").write_text("an older bundle\n")
    rename = os.rename
    aside, go = threading.Event(), threading.Event()

    def pauses_between_the_moves(source: Any, destination: Any) -> None:
        rename(source, destination)
        if ".old." in str(destination) and not aside.is_set():
            aside.set()
            assert go.wait(10)

    monkeypatch.setattr(os, "rename", pauses_between_the_moves)
    done: dict[str, Any] = {}

    def run(name: str, **how: Any) -> None:
        try:
            done[name] = install.place(to, within=root, **how)
        except BaseException as error:
            done[name] = error

    first = threading.Thread(target=run, args=("first",), kwargs={"replace": True})
    first.start()
    assert aside.wait(10)
    second = threading.Thread(target=run, args=("second",))
    second.start()
    second.join(0.5)
    # The second one waits. Nothing of the first one's was touched.
    assert second.is_alive() and "second" not in done and not to.exists()
    go.set()
    first.join(10)
    second.join(10)
    assert done == {"first": "replaced", "second": "same"}
    assert files(to) == files(install.bundle_source())
    assert sorted(path.name for path in (root / "vendor").iterdir()) == ["autoroute-client"]


def test_a_new_copy_a_killed_command_left_is_cleared_away(tmp_path: Path) -> None:
    root = project(tmp_path)
    to = root / "vendor/autoroute-client"
    install.place(to, within=root)
    # Killed while it was making its copy: part of the bundle, under the name of a new copy.
    left = root / "vendor/.autoroute-client.new.0123456789abcdef"
    left.mkdir()
    (left / "manifest.toml").write_bytes((to / "manifest.toml").read_bytes())
    (left / ".ai-rulez").mkdir()
    # A directory of that name with something else in it is somebody's.
    theirs = root / "vendor/.autoroute-client.new.fedcba9876543210"
    theirs.mkdir()
    (theirs / "notes.txt").write_text("mine\n")
    named = root / "vendor/.autoroute-client.new.mine"
    named.mkdir()
    # The reviewer's case: a file of the bundle's name that holds something else.
    edited = root / "vendor/.autoroute-client.new.00000000000000aa"
    edited.mkdir()
    (edited / "README.md").write_text("maintenance notes, not the bundle's README\n")
    # A file the killed command had only begun, and one it had not begun at all.
    begun = root / "vendor/.autoroute-client.new.00000000000000bb"
    begun.mkdir()
    (begun / "README.md").write_bytes((to / "README.md").read_bytes()[:40])
    (begun / "manifest.toml").write_bytes(b"")
    # An empty file of a name the bundle does not have is not the command's.
    other = root / "vendor/.autoroute-client.new.00000000000000cc"
    other.mkdir()
    (other / "TODO").write_bytes(b"")
    # Nor is a directory the bundle does not have, with nothing in it.
    roomy = root / "vendor/.autoroute-client.new.00000000000000dd"
    (roomy / "attic").mkdir(parents=True)
    # The reviewer's case: the beginning of the bundle's README, and beside it a
    # directory that can be searched and not listed, with somebody's file in it.
    closed = root / "vendor/.autoroute-client.new.00000000000000ee"
    (closed / ".ai-rulez").mkdir(parents=True)
    (closed / "README.md").write_bytes((to / "README.md").read_bytes()[:40])
    (closed / ".ai-rulez/keep.txt").write_text("mine\n")
    (closed / ".ai-rulez").chmod(0o100)
    cleared: list[Path] = []
    try:
        assert install.place(to, within=root, left=cleared) == "same"
        assert cleared == []
        assert sorted(path.name for path in (root / "vendor").iterdir()) == [
            ".autoroute-client.new.00000000000000aa",
            ".autoroute-client.new.00000000000000cc",
            ".autoroute-client.new.00000000000000dd",
            ".autoroute-client.new.00000000000000ee",
            ".autoroute-client.new.fedcba9876543210",
            ".autoroute-client.new.mine",
            "autoroute-client",
        ]
        # What could not be looked at was not opened to look, either.
        assert (closed / ".ai-rulez").stat().st_mode & 0o777 == 0o100
    finally:
        (closed / ".ai-rulez").chmod(0o700)
    assert (closed / ".ai-rulez/keep.txt").read_text() == "mine\n"
    assert (edited / "README.md").read_text().startswith("maintenance notes")


@pytest.mark.skipif(os.geteuid() == 0, reason="root deletes where nobody may")
def test_clearing_away_changes_nothing_but_the_copies_it_deletes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's cases: a closed directory around the bundle, and a closed one inside it."""
    root = project(tmp_path)
    vendor = root / "vendor"
    to = vendor / "autoroute-client"
    install.place(to, within=root)
    # A replacement was killed after its second move: the bundle it replaced lies beside.
    retired = vendor / ".autoroute-client.old.0123456789abcdef"
    shutil.copytree(to, retired)
    vendor.chmod(0o555)
    try:
        left: list[Path] = []
        assert install.place(to, within=root, left=left) == "same"
        # The bundle is what counts. The old copy is whole, named, and the directory as it was.
        assert left == [retired] and vendor.stat().st_mode & 0o777 == 0o555
        assert files(retired) == files(to)
        status, out, err = ran(capsys, "bundle", "--project", str(root))
        assert status == 0 and out.rstrip().endswith(": already there")
        assert f"note: {retired} is a copy an earlier replacement left" in err
    finally:
        vendor.chmod(0o755)
    assert install.place(to, within=root) == "same" and not retired.exists()
    # The reviewer's case, as far as one account can make it: a copy that can be
    # deleted as it is has no mode changed on the way. In a shared project it may
    # be a colleague's, whose modes are not this user's to change.
    changed: list[str] = []
    chmod = os.chmod

    def noted(path: Any, mode: int, **more: Any) -> None:
        changed.append(os.fspath(path))
        chmod(path, mode, **more)

    monkeypatch.setattr(os, "chmod", noted)
    (to / "README.md").write_text("an older bundle\n")
    assert install.place(to, replace=True, within=root) == "replaced"
    assert [path for path in changed if ".old." in path] == []
    assert sorted(path.name for path in vendor.iterdir()) == ["autoroute-client"]
    # A directory inside the old copy that can be searched and not listed.
    changed.clear()
    (to / "README.md").write_text("an older bundle\n")
    (to / ".ai-rulez/commands").chmod(0o100)
    (to / ".ai-rulez").chmod(0o500)
    left = []
    assert install.place(to, replace=True, within=root, left=left) == "replaced"
    # Only the two that were closed were opened, and only inside the old copy.
    assert sorted(path.split(".old.")[1][17:] for path in changed if ".old." in path) == [
        ".ai-rulez",
        ".ai-rulez/commands",
    ]
    # The old copy is gone, and the new one is closed as the old one was.
    assert left == [] and sorted(path.name for path in vendor.iterdir()) == ["autoroute-client"]
    assert (to / ".ai-rulez").stat().st_mode & 0o777 == 0o500
    (to / ".ai-rulez").chmod(0o700)
    (to / ".ai-rulez/commands").chmod(0o700)
    assert files(to) == files(install.bundle_source())

    # The reviewer's case: an empty directory in the old copy that is closed to
    # writing, in a copy whose modes are not this user's to change. An empty
    # directory goes by what the one it lies in allows: nothing has to be opened.
    def not_ours(path: Any, mode: int, **more: Any) -> None:
        if ".old." in os.fspath(path):
            raise PermissionError(errno.EPERM, os.strerror(errno.EPERM), os.fspath(path))
        chmod(path, mode, **more)

    monkeypatch.setattr(os, "chmod", not_ours)
    (to / "README.md").write_text("an older bundle\n")
    (to / "kept-empty").mkdir(mode=0o555)
    # And one that can be listed and not searched: to see that it is empty
    # takes no more than that.
    (to / "listed-only").mkdir()
    (to / "listed-only").chmod(0o444)
    left = []
    assert install.place(to, replace=True, within=root, left=left) == "replaced"
    assert left == [] and sorted(path.name for path in vendor.iterdir()) == ["autoroute-client"]


def test_what_a_bundle_was_closed_to_stays_closed(tmp_path: Path) -> None:
    """The reviewer's case: members of a bundle whose modes somebody set, and the record."""
    root = project(tmp_path)
    to = root / "vendor/autoroute-client"
    before = os.umask(0o022)
    try:
        install.place(to, within=root)
        (to / "README.md").write_text("an older bundle\n")
        (to / "README.md").chmod(0o640)
        (to / ".ai-rulez").chmod(0o700)
        (to / ".ai-rulez/commands").chmod(0o500)
        (to / "manifest.toml").chmod(0o444)
        to.chmod(0o750)
        assert install.place(to, replace=True, within=root) == "replaced"
        assert files(to) == files(install.bundle_source())
        modes = {
            name: (to / name).stat().st_mode & 0o777
            for name in ("", "README.md", ".ai-rulez", ".ai-rulez/commands", "manifest.toml")
        }
        assert modes == {
            "": 0o750,
            "README.md": 0o640,
            ".ai-rulez": 0o700,
            ".ai-rulez/commands": 0o500,
            "manifest.toml": 0o444,
        }
        # The old copy is gone, read-only directory and all.
        assert sorted(path.name for path in (root / "vendor").iterdir()) == ["autoroute-client"]
        (to / ".ai-rulez/commands").chmod(0o700)
        # The record of what was written is this user's alone, whatever it was made.
        target = of(root, "claude-code")
        install.install(target, WANTED)
        record = install.record_file()
        assert record.stat().st_mode & 0o777 == 0o600
        record.chmod(0o644)
        install.install(target, install.entry(submit=True))
        assert record.stat().st_mode & 0o777 == 0o600
        record.chmod(0o644)
        install.remove(target)
        assert record.stat().st_mode & 0o777 == 0o600
    finally:
        os.umask(before)


def ran(capsys: pytest.CaptureFixture[str], *arguments: str) -> tuple[int, str, str]:
    status = cli.main(["client", *arguments])
    captured = capsys.readouterr()
    return status, captured.out, captured.err


def test_the_client_commands_say_what_is_there(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = project(tmp_path)
    here = ["--project", str(root)]

    status, out, err = ran(capsys, "status", *here)
    assert (status, err) == (0, "")
    assert out.splitlines() == [
        f"claude-code  project  {root}/.mcp.json: not there",
        f"claude-code  user     {home}/.claude.json: not there",
        "                      to add it there: "
        "claude mcp add --scope user agent-router -- agent-router mcp serve",
        "claude-code  hook     not set up: a prompt that begins with the command is not handed "
        "to the router here (docs/clients.md)",
        "claude-code  command  not generated",
        f"codex        project  {root}/.codex/config.toml: not there",
        f"codex        user     {home}/.codex/config.toml: not there",
        "                      to add it there: "
        "codex mcp add agent-router -- agent-router mcp serve",
        "codex        hook     not set up: a prompt that begins with the command is not handed "
        "to the router here (docs/clients.md)",
        "codex        command  not generated",
    ]

    # The reviewer's case: a file a hook may be in, which is there and which
    # this program cannot read, is not a file without a hook. It is named,
    # the other files are still read, and nothing is called "not set up".
    read = json.loads
    for client, name in (("claude-code", ".claude/settings.json"), ("codex", ".codex/hooks.json")):
        hooked(root, client)
        file = root / name
        assert [hook.path for hook in install.hooks(root, client)] == [file]
        kept = file.read_text()

        def too_deep(text: str, kept: str = kept) -> Any:
            if text == kept:
                raise RecursionError
            return read(text)

        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(install.json, "loads", too_deep)
            unread: list[Path] = []
            assert install.hooks(root, client, unread) == [] and unread == [file]
            status, out, err = ran(capsys, "status", *here, "--client", client)
        assert status == 1, client
        assert err == (
            f"FAIL {file} cannot be read: whether {client} runs the hook from it is not "
            "known here\n"
        )
        assert f"{client:<12} hook     not known: 1 file(s) one may be in could not be read" in out
        assert "not set up" not in out
        # A file that is no JSON at all, beside one that holds the hook: both are said.
        other = home / (".claude/settings.json" if client == "claude-code" else ".codex/hooks.json")
        other.parent.mkdir(exist_ok=True)
        other.write_text("{not json")
        status, out, err = ran(capsys, "status", *here, "--client", client)
        assert status == 1 and err.startswith(f"FAIL {other} cannot be read: ")
        assert f"{client:<12} hook     {file}" in out and "not known" not in out
        # An empty file holds no hook, as an empty file of settings holds no entry.
        other.write_text("")
        assert ran(capsys, "status", *here, "--client", client)[0] != 1
        other.unlink()
        file.unlink()

    status, out, err = ran(capsys, "bundle", *here)
    assert (status, err) == (0, "")
    assert out == f"autoroute-client 0.1.0 {root}/vendor/autoroute-client: written\n"
    assert ran(capsys, "bundle", *here)[1].endswith(": already there\n")
    (root / "vendor/autoroute-client/README.md").write_text("mine now\n")
    status, out, err = ran(capsys, "bundle", *here)
    assert (status, out) == (1, "") and err.startswith("FAIL ") and "--replace" in err
    assert ran(capsys, "bundle", *here, "--replace")[1].endswith(": replaced\n")

    status, out, err = ran(capsys, "install", *here, "--client", "codex")
    assert (status, err) == (0, "")
    assert out == f"codex        {root}/.codex/config.toml: installed\n"
    assert not (root / ".mcp.json").exists()
    status, out, err = ran(capsys, "install", *here)
    assert (status, err) == (0, "")
    assert out.splitlines() == [
        f"claude-code  {root}/.mcp.json: installed",
        f"codex        {root}/.codex/config.toml: already installed",
    ]
    # The hook of one client, written for the other one, and of an older bundle.
    (root / ".codex/hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "UserPromptSubmit": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "agent-router-hook --client claude-code "
                                    "--bundle-version 0.0.9",
                                }
                            ]
                        }
                    ]
                }
            }
        )
    )
    status, out, err = ran(capsys, "status", *here, "--client", "codex")
    assert (status, err) == (2, "")
    assert out.splitlines()[0] == (
        f"codex        project  {root}/.codex/config.toml: installed{UNTRUSTED}"
    )
    assert out.splitlines()[3] == (
        f"codex        hook     {root}/.codex/hooks.json; runs for claude-code, not for codex; "
        "bundle 0.0.9; this router comes with 0.1.0"
    )
    # A hook the program itself refuses fails for every prompt, and a client lets those through.
    (root / ".codex/hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "UserPromptSubmit": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "agent-router-hook --client codex "
                                    "--bundle-version 0.1.0 --mode execute",
                                }
                            ]
                        }
                    ]
                }
            }
        )
    )
    status, out, err = ran(capsys, "status", *here, "--client", "codex")
    assert (status, err) == (2, "")
    assert out.splitlines()[3] == (
        f"codex        hook     {root}/.codex/hooks.json; NOT USABLE (unknown or empty option "
        "--mode): it fails for every prompt, and the client then lets the prompt through"
    )
    # A hook that hands tasks to one installation and an entry that follows another.
    named = "agent-router-hook --client codex --bundle-version 0.1.0 --config-dir '/srv/a b'"
    (root / ".codex/hooks.json").write_text(
        json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{"command": named}]}]}})
    )
    status, out, err = ran(capsys, "status", *here, "--client", "codex")
    assert (status, err) == (2, "")
    assert out.splitlines()[3] == (
        f"codex        hook     {root}/.codex/hooks.json; hands tasks to /srv/a b, and the "
        f"MCP entry follows runs of {home}/.config/agent-router: a run started here could not "
        "be followed"
    )
    assert ran(capsys, "install", *here, "--client", "codex", "--dir", "/srv/a b")[0] == 0
    status, out, err = ran(capsys, "status", *here, "--client", "codex", "--dir", "/srv/a b")
    assert (status, err) == (0, "") and "could not be followed" not in out
    assert ran(capsys, "install", *here, "--client", "codex")[0] == 0
    (root / ".codex/hooks.json").unlink()

    # Asked about another configuration directory, the entries are of an earlier installation.
    status, out, err = ran(capsys, "status", *here, "--dir", str(tmp_path / "config"))
    assert status == 2 and out.count("install updates it") == 2
    # Somebody's own entry in the way.
    (root / ".mcp.json").write_text('{"mcpServers": {"agent-router": {"url": "http://x"}}}')
    status, out, err = ran(capsys, "install", *here)
    assert status == 1 and "was changed since" in err
    assert out == f"codex        {root}/.codex/config.toml: already installed\n"
    status, out, err = ran(capsys, "remove", *here)
    assert status == 1 and "--force removes it" in err
    assert out == f"codex        {root}/.codex/config.toml: removed\n"
    assert ran(capsys, "remove", *here, "--force")[0] == 0
    assert sorted(path for path in files(root) if not path.startswith("vendor/")) == []
    # A file nobody can read is a failure, and the rest is still shown.
    (root / ".mcp.json").write_text("{")
    status, out, err = ran(capsys, "status", *here)
    assert status == 1 and err.startswith("FAIL ") and "codex        project" in out
