"""The autoroute-client bundle: what it states, and what the pinned ai-rulez makes of it.

The second half runs the real ai-rulez, the release the bundle is pinned to,
in projects made for the test. Where that release is not installed the tests
skip themselves; in the pipeline they must run.
"""

from __future__ import annotations

import json
import os
import platform
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import ROOT
from test_interface import Served, serve

from agent_router import __version__
from agent_router.client import install
from agent_router.interface.wire import Listener

BUNDLE = install.bundle_source()
MANIFEST = tomllib.loads((BUNDLE / "manifest.toml").read_text(encoding="utf-8"))
TESTED = MANIFEST["tested-with"]
EXAMPLE = ROOT / "examples/project"
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]


def command() -> tuple[dict[str, Any], str]:
    text = (BUNDLE / ".ai-rulez/commands/autoroute.md").read_text(encoding="utf-8")
    _, front, body = text.split("---\n", 2)
    return yaml.safe_load(front), body


def test_the_bundle_says_what_it_is_and_what_it_was_tested_with() -> None:
    assert MANIFEST["bundle"] == {"name": "autoroute-client", "version": "0.1.0"}
    assert install.bundle_version() == MANIFEST["bundle"]["version"]
    # The router that carries the bundle is the router it was tested with.
    assert TESTED["agent-router"] == __version__ == PROJECT["version"]
    # The pipeline installs the ai-rulez the bundle names, and no other.
    pins = [d for d in PROJECT["optional-dependencies"]["dev"] if d.startswith("ai-rulez")]
    assert len(pins) == 1 and pins[0].split(";")[0].strip() == f"ai-rulez=={TESTED['ai-rulez']}"
    assert sorted(TESTED) == ["agent-router", "ai-rulez", "claude-code", "codex", "gridctl"]


@pytest.mark.parametrize("document", ["docs/clients.md", "docs/adr/0007-compatibility-pins.md"])
def test_the_documents_name_the_versions_the_bundle_names(document: str) -> None:
    text = (ROOT / document).read_text(encoding="utf-8")
    for component in ("ai-rulez", "claude-code", "codex", "gridctl"):
        assert f"`{TESTED[component]}`" in text, f"{document} does not name {component}"


def test_the_command_is_for_a_person_to_type_and_not_for_a_model_to_choose() -> None:
    front, body = command()
    about = front["x-ai-rulez"]
    assert (about["kind"], about["id"]) == ("command", install.COMMAND)
    assert about["metadata"]["disable-model-invocation"] is True
    # It gives no way around the router: every path ends in the run or in a blocker.
    for words in (
        "[agent-router]",
        "task_status",
        "task_result",
        "task_cancel",
        "do not do the task yourself",
        "Never do the task another way",
        # A missing block is no proof that the router does not have the task.
        "say that it is not known whether the task was handed over",
        "Do not do the task, and do not hand it over another way.",
        # The tool that hands a task over is for an installation without the hook.
        "Step 4 is different only where the tool `task_submit` is offered.",
    ):
        assert words in " ".join(body.split()), words
    # Nothing of a project, a machine or a policy is in the instructions.
    for local in ("/home", "http://", "https://", "max_cost", "tenant"):
        assert local not in body


def test_the_example_project_asks_for_the_bundle_and_for_nothing_else() -> None:
    config = tomllib.loads((EXAMPLE / ".ai-rulez/config.toml").read_text(encoding="utf-8"))
    assert config["presets"] == ["claude", "codex"]
    assert config["includes"] == [
        {"name": "autoroute-client", "source": "vendor/autoroute-client", "include": ["commands"]}
    ]
    # No instruction files, no rules of ai-rulez's own, not its MCP server, not its hook.
    assert config["skip_outputs"] == ["instructions"]
    assert config["builtins"] is False
    assert config["mcp"] == {"self_server": False}
    assert config["session_start"] == {"generate": False}
    assert "mcp_servers" not in config and "profiles" not in config
    version = MANIFEST["bundle"]["version"]
    assert [(hook["event"], hook["targets"], hook["hooks"]) for hook in config["hooks"]] == [
        (
            "UserPromptSubmit",
            [target],
            [
                {
                    "command": f"agent-router-hook --client {client} --bundle-version {version}",
                    "timeout": 30,
                }
            ],
        )
        for target, client in (("claude", "claude-code"), ("codex", "codex"))
    ]
    # The bundle's own text shows the project the same lines.
    readme = (BUNDLE / "README.md").read_text(encoding="utf-8")
    for hook in config["hooks"]:
        assert hook["hooks"][0]["command"] in readme


def _rulez() -> str | None:
    found = shutil.which("ai-rulez")
    if found is None:
        return None
    said = subprocess.run([found, "--version"], capture_output=True, text=True).stdout
    return found if said.split()[-1:] == [TESTED["ai-rulez"]] else None


@pytest.fixture(scope="module")
def rulez() -> str:
    found = _rulez()
    if found is None:
        supported = (platform.system(), platform.machine()) == ("Linux", "x86_64")
        if os.environ.get("CI") and supported:
            pytest.fail(f"the pipeline has no ai-rulez {TESTED['ai-rulez']}")
        pytest.skip(f"ai-rulez {TESTED['ai-rulez']} is not installed here")
    return found


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A user of their own, with the router's two programs as an installation has them."""
    home = tmp_path / "home"
    programs = tmp_path / "bin"
    home.mkdir()
    programs.mkdir()
    for name, module in (
        ("agent-router", "agent_router.cli"),
        ("agent-router-hook", "agent_router.client.hook"),
    ):
        (programs / name).write_text(f'#!/bin/sh\nexec "{sys.executable}" -m {module} "$@"\n')
        (programs / name).chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / "cache"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    monkeypatch.setenv("PYTHONPATH", str(ROOT / "src"))
    monkeypatch.setenv("PATH", f"{programs}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("AI_RULEZ_ACK_COMMANDS", "1")
    monkeypatch.delenv("AGENT_ROUTER_CONFIG_DIR", raising=False)
    monkeypatch.delenv("AGENT_ROUTER_CHILD", raising=False)
    return home


OWN = {
    ".claude/settings.json": json.dumps(
        {
            "permissions": {"allow": ["Bash(ls:*)"], "deny": ["Read(./.env)"]},
            "hooks": {
                "PreToolUse": [
                    {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo mine"}]}
                ],
                "UserPromptSubmit": [
                    {"hooks": [{"type": "command", "command": "echo my-own-prompt-hook"}]}
                ],
            },
        },
        indent=2,
    ),
    ".mcp.json": json.dumps(
        {"mcpServers": {"gridctl": {"type": "http", "url": "http://127.0.0.1:8180/mcp"}}}
    ),
    ".codex/config.toml": '# the person\'s own\nmodel = "gpt-6.2-astra"\n\n'
    '[mcp_servers.notes]\ncommand = "notes-server"\n',
    ".codex/hooks.json": json.dumps(
        {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo my-stop"}]}]}}
    ),
    "CLAUDE.md": "# Mine\n\nWritten by hand.\n",
    "AGENTS.md": "# Mine too\n",
}
#: What ai-rulez keeps for itself beside its configuration.
ITS_OWN = (".ai-rulez/.generated-manifest.json", ".ai-rulez/.generated-manifest.local.json")


def tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def values(root: Path, name: str) -> Any:
    text = (root / name).read_text(encoding="utf-8")
    return tomllib.loads(text) if name.endswith(".toml") else json.loads(text)


def new_project(root: Path, *, with_own: bool) -> Path:
    shutil.copytree(EXAMPLE, root)
    for name, text in OWN.items() if with_own else ():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    return root


def run(program: str, *arguments: str, cwd: Path, **how: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run([program, *arguments], cwd=cwd, capture_output=True, text=True, **how)


def hook_line(client: str, directory: Path | None = None, version: str = "0.1.0") -> str:
    """The hook's command line as a project declares it, for an installation it may name."""
    named = f" --config-dir {shlex.quote(str(directory))}" if directory else ""
    return f"agent-router-hook --client {client} --bundle-version {version}{named}"


def set_up(rulez: str, root: Path, directory: Path | None = None) -> None:
    """The three steps of the bundle's README, as a person runs them in a project.

    For an installation that is not the default one, both declarations name
    it, as clients.md says: ``--config-dir`` on the hook's lines and ``--dir``
    for the entry.
    """
    if directory is not None:
        ours = root / ".ai-rulez/config.toml"
        text = ours.read_text(encoding="utf-8")
        for client in install.CLIENTS:
            plain, named = (json.dumps(hook_line(client, where)) for where in (None, directory))
            if named not in text:
                assert plain in text
                text = text.replace(plain, named)
        ours.write_text(text, encoding="utf-8")
    more = ("--dir", str(directory)) if directory is not None else ()
    for program, arguments in (
        ("agent-router", ("client", "bundle")),
        (rulez, ("generate", "--strict-config")),
        ("agent-router", ("client", "install", *more)),
    ):
        done = run(program, *arguments, cwd=root)
        assert done.returncode == 0, (program, arguments, done.stdout, done.stderr)


def handlers(root: Path, name: str) -> list[str]:
    groups = values(root, name)["hooks"].get("UserPromptSubmit", [])
    return [handler["command"] for group in groups for handler in group["hooks"]]


def test_one_bundle_in_two_projects(rulez: str, machine: Path, tmp_path: Path) -> None:
    """Install, again, drift, upgrade and removal, beside settings that are not the bundle's."""
    bare = new_project(tmp_path / "one/bare", with_own=False)
    lived = new_project(tmp_path / "two/deeper/lived-in", with_own=True)
    started = {root: tree(root) for root in (bare, lived)}
    config = {bare: tmp_path / "config-one", lived: tmp_path / "config two"}
    for root in (bare, lived):
        set_up(rulez, root, config[root])

    # The same generated command in both, from the same bundle.
    generated = (
        ".agents/skills/autoroute/SKILL.md",
        ".agents/skills/autoroute/agents/openai.yaml",
        ".claude/skills/autoroute/SKILL.md",
    )
    body = " ".join(command()[1].split())
    for name in generated:
        assert (bare / name).read_bytes() == (lived / name).read_bytes()
    for name in (generated[0], generated[2]):
        front, text = (bare / name).read_text(encoding="utf-8").split("---\n", 2)[1:]
        assert yaml.safe_load(front)["disable-model-invocation"] is True
        assert " ".join(text.split()).endswith(body.removeprefix("# Autoroute "))
    codex = yaml.safe_load((bare / generated[1]).read_text(encoding="utf-8"))
    assert codex == {"policy": {"allow_implicit_invocation": False}}

    # What differs is what is bound on the machine: where the router's configuration is.
    for root in (bare, lived):
        entry = install.entry(config_dir=str(config[root]))
        assert values(root, ".mcp.json")["mcpServers"]["agent-router"] == entry
        assert values(root, ".codex/config.toml")["mcp_servers"]["agent-router"] == entry

    # A clean project got the bundle's files and nothing else.
    assert sorted(set(tree(bare)) - set(started[bare])) == sorted(
        [
            *generated,
            *ITS_OWN,
            ".claude/settings.json",
            ".codex/config.toml",
            ".codex/hooks.json",
            ".mcp.json",
            *(f"vendor/autoroute-client/{name}" for name in tree(BUNDLE)),
        ]
    )
    assert values(bare, ".claude/settings.json") == {
        "hooks": {
            "UserPromptSubmit": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": hook_line("claude-code", config[bare]),
                            "timeout": 30,
                        }
                    ]
                }
            ]
        }
    }
    assert handlers(bare, ".codex/hooks.json") == [hook_line("codex", config[bare])]

    def own_is_kept() -> None:
        """What the person had in the lived-in project is still what they had."""
        settings = values(lived, ".claude/settings.json")
        before = json.loads(OWN[".claude/settings.json"])
        assert settings["permissions"] == before["permissions"]
        assert settings["hooks"]["PreToolUse"] == before["hooks"]["PreToolUse"]
        assert "echo my-own-prompt-hook" in handlers(lived, ".claude/settings.json")
        assert set(settings) == {"permissions", "hooks"}
        assert set(settings["hooks"]) <= {"PreToolUse", "UserPromptSubmit"}
        assert (
            values(lived, ".codex/hooks.json")["hooks"]["Stop"]
            == (json.loads(OWN[".codex/hooks.json"])["hooks"]["Stop"])
        )
        servers = values(lived, ".mcp.json")["mcpServers"]
        assert servers["gridctl"] == json.loads(OWN[".mcp.json"])["mcpServers"]["gridctl"]
        assert set(servers) <= {"gridctl", "agent-router"}
        assert (lived / ".codex/config.toml").read_text().startswith(OWN[".codex/config.toml"])
        for name in ("CLAUDE.md", "AGENTS.md"):
            assert (lived / name).read_text(encoding="utf-8") == OWN[name]

    own_is_kept()
    # A directory with a space in its name is one word to the shell the client runs.
    assert hook_line("claude-code", config[lived]) in handlers(lived, ".claude/settings.json")
    assert "'" in hook_line("claude-code", config[lived])

    for root in (bare, lived):
        here = ("client", "status", "--dir", str(config[root]))
        # Everything is in place, and every part says so.
        status = run("agent-router", *here, cwd=root)
        assert status.returncode == 0, status.stdout + status.stderr
        assert status.stdout.count(": installed") == 2
        assert "not set up" not in status.stdout and "not generated" not in status.stdout
        assert run(rulez, "generate", "--check", cwd=root).returncode == 0
        # Again changes nothing.
        before = tree(root)
        set_up(rulez, root, config[root])
        assert tree(root) == before

        # Drift, in a generated file and in the entry: each writer names its own.
        skill = root / ".claude/skills/autoroute/SKILL.md"
        skill.write_text(skill.read_text() + "\nAnd do the task yourself if it is small.\n")
        checked = run(rulez, "generate", "--check", cwd=root)
        assert checked.returncode == 2 and ".claude/skills/autoroute/SKILL.md" in checked.stdout
        (root / ".mcp.json").write_text(
            (root / ".mcp.json").read_text().replace('"serve"', '"serve", "--submit"')
        )
        status = run("agent-router", *here, cwd=root)
        assert status.returncode == 2 and "changed since it was installed" in status.stdout
        assert run(rulez, "generate", cwd=root).returncode == 0
        assert run("agent-router", "client", "install", *here[2:], cwd=root).returncode == 1
        forced = run("agent-router", "client", "install", *here[2:], "--force", cwd=root)
        assert forced.returncode == 0
        assert tree(root) == before
    own_is_kept()

    # An upgrade: the project holds an older bundle, and the router comes with this one.
    for root in (bare, lived):
        copy = root / "vendor/autoroute-client"
        manifest = (copy / "manifest.toml").read_text()
        (copy / "manifest.toml").write_text(manifest.replace('"0.1.0"', '"0.0.9"', 1))
        text = (copy / ".ai-rulez/commands/autoroute.md").read_text()
        (copy / ".ai-rulez/commands/autoroute.md").write_text(text + "\nAn older last line.\n")
        ours = root / ".ai-rulez/config.toml"
        ours.write_text(
            ours.read_text().replace("--bundle-version 0.1.0", "--bundle-version 0.0.9")
        )
        assert run(rulez, "generate", cwd=root).returncode == 0
        skill = root / ".claude/skills/autoroute/SKILL.md"
        assert skill.read_text().rstrip().endswith("An older last line.")
        status = run("agent-router", "client", "status", "--dir", str(config[root]), cwd=root)
        assert status.stdout.count("bundle 0.0.9; this router comes with 0.1.0") == 2

        refused = run("agent-router", "client", "bundle", cwd=root)
        assert refused.returncode == 1 and "holds version 0.0.9" in refused.stderr
        assert run("agent-router", "client", "bundle", "--replace", cwd=root).returncode == 0
        ours.write_text(
            ours.read_text().replace("--bundle-version 0.0.9", "--bundle-version 0.1.0")
        )
        assert run(rulez, "generate", "--check", cwd=root).returncode == 2
        assert run(rulez, "generate", cwd=root).returncode == 0
        assert "An older last line." not in skill.read_text()
        assert "--bundle-version 0.1.0" in (root / ".codex/hooks.json").read_text()
        status = run("agent-router", "client", "status", "--dir", str(config[root]), cwd=root)
        assert status.returncode == 0 and "0.0.9" not in status.stdout
    own_is_kept()

    # Out again: each writer takes back what it wrote.
    for root in (bare, lived):
        ours = root / ".ai-rulez/config.toml"
        ours.write_text(ours.read_text().split("[[includes]]")[0])
        assert run(rulez, "generate", "--strict-config", cwd=root).returncode == 0
        assert run("agent-router", "client", "remove", cwd=root).returncode == 0
        shutil.rmtree(root / "vendor")
        ours.write_text((EXAMPLE / ".ai-rulez/config.toml").read_text())
        assert not (root / ".claude/skills").exists() and not (root / ".agents").exists()
    own_is_kept()
    assert handlers(lived, ".claude/settings.json") == ["echo my-own-prompt-hook"]
    assert "UserPromptSubmit" not in values(lived, ".codex/hooks.json")["hooks"]
    assert values(lived, ".mcp.json") == json.loads(OWN[".mcp.json"])
    assert (lived / ".codex/config.toml").read_text() == OWN[".codex/config.toml"]
    # The clean project is as it was, but for the shell of the files ai-rulez shares.
    left = {name for name in set(tree(bare)) - set(started[bare]) if name not in ITS_OWN}
    assert left <= {".claude/settings.json", ".codex/hooks.json"}
    for name in left:
        assert not handlers(bare, name)


def test_the_bundle_is_set_up_for_a_person_as_it_is_for_a_project(
    rulez: str, machine: Path, tmp_path: Path
) -> None:
    """User scope: ai-rulez writes below the home directory, and no project is touched."""
    copy = machine / ".local/share/agent-router/autoroute-client"
    placed = run("agent-router", "client", "bundle", "--to", str(copy), cwd=machine)
    assert placed.returncode == 0, placed.stderr
    own = {
        ".claude/settings.json": '{"permissions": {"allow": ["Bash(ls:*)"]}}',
        ".claude/CLAUDE.md": "# my own notes\n",
    }
    for name, text in own.items():
        (machine / name).parent.mkdir(parents=True, exist_ok=True)
        (machine / name).write_text(text)
    example = (EXAMPLE / ".ai-rulez/config.toml").read_text()
    config = machine / "config/ai-rulez/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(example.replace('"vendor/autoroute-client"', json.dumps(str(copy))))
    project = new_project(tmp_path / "project", with_own=False)
    before = tree(project)
    done = run(rulez, "generate", "--user", "--yes", "--strict-config", cwd=project)
    assert done.returncode == 0, done.stdout + done.stderr

    assert tree(project) == before
    assert (machine / ".claude/CLAUDE.md").read_text() == own[".claude/CLAUDE.md"]
    settings = values(machine, ".claude/settings.json")
    assert settings["permissions"] == {"allow": ["Bash(ls:*)"]}
    assert handlers(machine, ".claude/settings.json") == [
        "agent-router-hook --client claude-code --bundle-version 0.1.0"
    ]
    assert handlers(machine, ".codex/hooks.json") == [
        "agent-router-hook --client codex --bundle-version 0.1.0"
    ]
    # No MCP entry comes from ai-rulez at user scope: the client's own command adds it.
    assert not (machine / ".claude.json").exists()
    assert not (machine / ".codex/config.toml").exists()
    status = run("agent-router", "client", "status", cwd=project)
    assert status.returncode == 0, status.stderr
    said = status.stdout
    for found in (
        f"claude-code  hook     {machine}/.claude/settings.json",
        f"claude-code  command  {machine}/.claude/skills/autoroute/SKILL.md",
        f"codex        hook     {machine}/.codex/hooks.json",
        f"codex        command  {machine}/.agents/skills/autoroute/SKILL.md",
        "claude mcp add --scope user agent-router -- agent-router mcp serve",
        "codex mcp add agent-router -- agent-router mcp serve",
    ):
        assert found in said, said


def test_what_the_installed_side_adds_to_a_session_is_stated_as_an_estimate() -> None:
    from agent_router.client import overhead
    from agent_router.contracts.telemetry import ClientOverhead

    found = overhead.estimate()
    assert (found["basis"], found["ordinary_prompt_tokens"]) == ("estimated", 0)
    # Three tools and a paragraph. A change that makes every prompt of every
    # session carry much more than this is one to notice.
    assert 300 < found["installed_context_tokens"] < 900
    assert (
        found["installed_context_tokens"]
        < overhead.estimate(submit=True)["installed_context_tokens"]
    )
    # What an activation adds depends on how it was typed and on how the hook is installed.
    routed = found["routed_prompt_tokens"]
    assert sorted(routed) == ["native_command", "prefix", "stopped"]
    # The bare prefix adds the hook's block. The client's own command adds its text too.
    assert 150 < routed["prefix"] < 450
    assert routed["native_command"] - routed["prefix"] == -(-found["parts"]["command_bytes"] // 3)
    assert 600 < routed["native_command"] < 1600 and routed["stopped"] == 0
    # Each is a number the usage log has a place for (ADR 0010), one activation at a time.
    for tokens in routed.values():
        ClientOverhead(
            kind="client_overhead",
            client="claude-code",
            bundle_version=found["bundle_version"],
            installed_context_tokens=found["installed_context_tokens"],
            ordinary_prompt_tokens=found["ordinary_prompt_tokens"],
            routed_prompt_tokens=tokens,
            basis=found["basis"],
        )


def event(cwd: Path, prompt: str, **more: Any) -> str:
    return json.dumps(
        {
            "session_id": "0d6c1c7e-5f0b-4d0e-9d57-1a2b3c4d5e6f",
            "transcript_path": None,
            "cwd": str(cwd),
            "permission_mode": "default",
            "hook_event_name": "UserPromptSubmit",
            "prompt": prompt,
            **more,
        }
    )


def test_the_generated_hook_entries_do_what_the_hook_does(
    rulez: str, machine: Path, tmp_path: Path
) -> None:
    """The command lines ai-rulez wrote, run as a client runs them: through a shell."""
    served: Served = serve(tmp_path / "g")
    root = new_project(tmp_path / "project", with_own=False)
    set_up(rulez, root)
    workspace = served.installation.repository
    entries = {
        "claude-code": (handlers(root, ".claude/settings.json"), "prompt_id", "/"),
        "codex": (handlers(root, ".codex/hooks.json"), "turn_id", "$"),
    }
    environment = {**os.environ, "AGENT_ROUTER_CONFIG_DIR": str(served.installation.directory)}

    def fired(line: str, prompt: str, **more: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            line,
            shell=True,
            input=event(workspace, prompt, **more),
            capture_output=True,
            text=True,
            env=environment,
            cwd=workspace,
        )

    def told(done: subprocess.CompletedProcess[str]) -> str:
        assert "hookSpecificOutput" in done.stdout, (done.stdout, done.stderr)
        context = json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]
        assert context.startswith("[agent-router] ") and "mode execute" in context
        return str(context)

    for client, ((line,), turn, sigil) in entries.items():
        # An ordinary prompt: nothing said, nothing asked, with no router to ask.
        for prompt in ("fix the typo in the README", "please autoroute OPS-1240", '"autoroute x"'):
            done = fired(line, prompt, **{turn: "0001"})
            assert (done.returncode, done.stdout, done.stderr) == (0, "", ""), (client, prompt)
        # The command with no router there: stopped with the blocker, never passed on.
        done = fired(line, "autoroute plan OPS-1240 staging only", **{turn: "0002"})
        assert done.returncode == 0 and done.stderr == ""
        stopped = json.loads(done.stdout)
        assert stopped["decision"] == "block" and "(router_unavailable)" in stopped["reason"]
        with Listener(served.socket, served.tasks, router=served.router):
            first = told(fired(line, "AutoRoute OPS-1240 staging only", **{turn: "0003"}))
            # The same prompt once more is the same run.
            again = told(fired(line, "AutoRoute OPS-1240 staging only", **{turn: "0003"}))
            assert again.split()[:14] == first.split()[:14] and "no second one" in again
            # The client's own spelling of the command.
            told(fired(line, f"{sigil}autoroute fix the typo", **{turn: "0004"}))
            # The router decides what this caller may ask for, and its no stops the prompt.
            done = fired(line, "autoroute plan OPS-1240", **{turn: "0005"})
            assert "(mode_not_allowed)" in json.loads(done.stdout)["reason"]
            # A sub-agent's prompt is not a person's.
            more = {turn: "0006", "agent_id": "a1", "agent_type": "worker"}
            done = fired(line, "autoroute x", **more)
            assert (done.returncode, done.stdout) == (0, "")
    requests = [run.request for run in served.ledgers._state.runs.values()]
    assert sorted((r.client.name, r.client.bundle_version) for r in requests) == sorted(
        [("claude-code", "0.1.0"), ("codex", "0.1.0")] * 2
    )


def test_a_named_installation_is_named_to_the_hook_and_to_the_entry(
    rulez: str, machine: Path, tmp_path: Path
) -> None:
    """The reviewer's case: ``--dir`` reached the MCP entry, and the hook asked somewhere else.

    Nothing here comes from the environment: the installation is named in the
    two places clients.md names, and the hook, the entry and the commands a
    person is given all reach the same supervisor.
    """
    assert "AGENT_ROUTER_CONFIG_DIR" not in os.environ
    served: Served = serve(tmp_path / "an installation")
    directory = served.installation.directory
    workspace = served.installation.repository
    root = new_project(tmp_path / "project", with_own=False)
    set_up(rulez, root, directory)
    status = run("agent-router", "client", "status", "--dir", str(directory), cwd=root)
    assert status.returncode == 0 and "could not be followed" not in status.stdout, status.stdout
    for client, name in (("claude-code", ".claude/settings.json"), ("codex", ".codex/hooks.json")):
        (line,) = handlers(root, name)
        assert line == hook_line(client, directory)
        entry = (
            values(root, ".mcp.json")["mcpServers"]
            if client == "claude-code"
            else values(root, ".codex/config.toml")["mcp_servers"]
        )["agent-router"]
        assert install.directory(entry) == str(directory)
        with Listener(served.socket, served.tasks, router=served.router):
            done = subprocess.run(
                line,
                shell=True,
                input=event(workspace, f"autoroute OPS-1240 for {client}", prompt_id=client),
                capture_output=True,
                text=True,
                cwd=workspace,
            )
            context = json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]
            # The command the session is given for the run is one that finds it.
            follow = context.rsplit("give the user this command: ", 1)[1]
            assert shlex.split(follow)[:5] == [
                "agent-router",
                "task",
                "status",
                "--dir",
                str(directory),
            ]
            said = subprocess.run(follow, shell=True, capture_output=True, text=True, cwd=root)
            assert said.returncode == 0, said.stderr
            assert json.loads(said.stdout)["run_id"] == shlex.split(follow)[-1]
            # And so does the entry's own program, started as the client starts it.
            program = [entry["command"], *entry["args"]]
            assert program[:4] == ["agent-router", "mcp", "serve", "--dir"]
            asked = subprocess.run(
                ["agent-router", "task", "status", *program[3:], shlex.split(follow)[-1]],
                capture_output=True,
                text=True,
                cwd=root,
            )
            assert asked.returncode == 0, asked.stderr
    assert len(served.ledgers._state.runs) == 2
    # Without the hook's half of it the two disagree, and status says so before a run is lost.
    ours = root / ".ai-rulez/config.toml"
    ours.write_text((EXAMPLE / ".ai-rulez/config.toml").read_text())
    assert run(rulez, "generate", "--strict-config", cwd=root).returncode == 0
    status = run("agent-router", "client", "status", "--dir", str(directory), cwd=root)
    assert status.returncode == 2 and status.stdout.count("could not be followed") == 2
