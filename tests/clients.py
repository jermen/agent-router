"""What the tests of the runtime adapters are made of: a stand-in client, a seat, a task.

``fake`` makes a program that prints what a test tells it to and notes what
it was started with (``fake_client.py``). The lines below are in the shape
the real clients were seen to print (ADR 0014, "What was checked, and against
what"): the tests of the ordinary suite hold the adapters to these shapes,
and ``test_runtime_live.py`` holds the shapes to the real programs.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import yaml

from agent_router.config.credentials import Secret
from agent_router.contracts.project import AccountBinding, AccountIdentity
from agent_router.contracts.registry import ModelEntry, ModelRegistry
from agent_router.contracts.run import AgentRun
from agent_router.runtime.base import Seat, Task
from agent_router.tools.projection import Projected

ROOT = Path(__file__).resolve().parents[1]
VALID = ROOT / "fixtures" / "v1" / "valid"
REGISTRY = ModelRegistry.parse(
    yaml.safe_load((VALID / "ModelRegistry" / "three-manufacturers.yaml").read_text())
)
#: Made here at run time: nothing in the repository reads like a credential.
KEY = "-".join(("key", "of", "a", "test", "0123456789"))
#: Whom the stand-ins' logins are signed in as, and in which organization or workspace.
EMAIL = "alice@example.com"
ORGANIZATION = "00000000-0000-4000-8000-00000000000a"
IDENTITY = AccountIdentity(email=EMAIL, organization=ORGANIZATION)


def fake(directory: Path, name: str, rules: list[dict[str, Any]]) -> Path:
    """A program named ``name`` in ``directory`` that follows ``rules``."""
    directory.mkdir(parents=True, exist_ok=True)
    program = directory / name
    source = (ROOT / "tests" / "fake_client.py").read_text(encoding="utf-8")
    program.write_text(f"#!{sys.executable} -I\n{source}", encoding="utf-8")
    program.chmod(0o755)
    (directory / f"{name}.json").write_text(json.dumps(rules), encoding="utf-8")
    return program


def seen(program: Path) -> list[dict[str, Any]]:
    """Every start of a fake program, in order."""
    notes = program.with_name(program.name + ".seen")
    if not notes.exists():
        return []
    return [json.loads(line) for line in notes.read_text(encoding="utf-8").splitlines()]


def heard(program: Path) -> list[list[dict[str, Any]]]:
    """What a fake JSON-RPC server was asked, each time it was started."""
    notes = program.with_name(program.name + ".heard")
    if not notes.exists():
        return []
    return [json.loads(line) for line in notes.read_text(encoding="utf-8").splitlines()]


def entry(model: str, *, key: bool = False) -> ModelEntry:
    """An entry of the registry of the fixtures, as it is or paid by key."""
    found = next(one for one in REGISTRY.models if one.id == model)
    if not key:
        return found
    document = found.model_dump(mode="json")
    document["auth"] = {"mode": "api_key", "credential": "env:AGENT_ROUTER_TEST_KEY"}
    document["cost"] = {
        "kind": "metered",
        "input_usd_per_mtok": "3.00",
        "output_usd_per_mtok": "15.00",
    }
    return ModelEntry.parse(document)


def seat(
    program: Path,
    model: str,
    *,
    home: Path | None = None,
    identity: AccountIdentity | None = IDENTITY,
) -> Seat:
    """A seat for ``model``: by the login in ``home``, or by a key when no home is given."""
    found = entry(model, key=home is None)
    if home is None:
        return Seat(entry=found, program=program, key=Secret(KEY))
    account = AccountBinding(
        name=found.account,
        runtime_adapter=found.runtime_adapter,
        tenant=found.tenant,
        credential=found.auth.credential,
        home=str(home),
        identity=identity,
    )
    return Seat(entry=found, program=program, account=account)


def queued(of: Seat, *, writable: bool = False, number: int = 1) -> AgentRun:
    """A dispatch of the seat's model that was authorized and not started."""
    document = json.loads((VALID / "AgentRun" / "queued-planner.json").read_text())
    document["agent_run_id"] = f"arun_{number:032x}"
    document["node"] = "change" if writable else "review"
    document["role"] = "implementer" if writable else "reviewer"
    document["mcp_profile"] = "worker" if writable else "reviewer"
    document["workspace"] = {
        "kind": "worktree" if writable else "snapshot",
        "base_revision": "1" * 40,
        "writable": writable,
    }
    document["model"] = {
        "registry_id": of.entry.id,
        "manufacturer": of.entry.manufacturer,
        "runtime_adapter": of.entry.runtime_adapter,
        "requested_model": of.entry.model,
        "actual_model": None,
    }
    return AgentRun.parse(document)


def task(
    directory: Path,
    of: Seat,
    *,
    writable: bool = False,
    prompt: str = "Say that it is done.",
    seconds: float = 30.0,
    tools: Projected | None = None,
    number: int = 1,
) -> Task:
    """A task for the seat in directories of its own under ``directory``."""
    work = directory / f"work-{number}"
    work.mkdir(parents=True, exist_ok=True)
    return Task(
        run=queued(of, writable=writable, number=number),
        prompt=prompt,
        workdir=work,
        scratch=directory / f"run-{number}",
        seconds=seconds,
        tools=tools,
    )


# --- Claude Code, as 2.1.336 prints with ``--output-format stream-json --verbose`` -------------


#: The built-in tools of a reader given the run's tools: it loads their definitions when it
#: searches for one (ADR 0029).
SEARCHING = ("Glob", "Grep", "Read", "ToolSearch")


def claude_init(
    *,
    tools: tuple[str, ...] = ("Glob", "Grep", "Read"),
    mode: str = "dontAsk",
    servers: tuple[tuple[str, str], ...] = (),
    model: str = "claude-sonnet-5-5",
    source: str = "{api_key_source}",
) -> dict[str, Any]:
    """The first event of a run. ``apiKeySource`` is the key's variable when the stand-in was
    given one and ``none`` otherwise, as the client says it, unless ``source`` says else."""
    return {
        "type": "system",
        "subtype": "init",
        "cwd": "/work",
        "session_id": "00000000-0000-4000-8000-000000000001",
        "tools": list(tools),
        "mcp_servers": [{"name": name, "status": status} for name, status in servers],
        "model": model,
        "permissionMode": mode,
        "apiKeySource": source,
        "claude_code_version": "2.1.336",
        # What it loaded of a home or a project, as the release says it: nothing.
        "skills": [],
        "slash_commands": [],
    }


def claude_assistant(
    text: str = "It is done.",
    *,
    model: str = "claude-sonnet-5-5",
    tool: tuple[str, Any] | None = None,
) -> dict[str, Any]:
    content: list[dict[str, Any]] = [{"type": "text", "text": text}]
    if tool is not None:
        content = [{"type": "tool_use", "id": "toolu_1", "name": tool[0], "input": tool[1]}]
    return {
        "type": "assistant",
        "message": {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": content,
        },
    }


def claude_result(text: str = "It is done.", **more: Any) -> dict[str, Any]:
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "api_error_status": None,
        "result": text,
        "terminal_reason": "completed",
        "num_turns": 1,
        "permission_denials": [],
        "total_cost_usd": 0.00024,
        "usage": {
            "input_tokens": 21,
            "cache_creation_input_tokens": 3,
            "cache_read_input_tokens": 5,
            "output_tokens": 7,
        },
        **more,
    }


def claude_status(**changed: Any) -> dict[str, Any]:
    """What ``claude auth status --json`` says of a subscription login (2.1.336)."""
    return {
        "loggedIn": True,
        "authMethod": "claude.ai",
        "apiProvider": "firstParty",
        "email": EMAIL,
        "orgId": ORGANIZATION,
        "orgName": "Example",
        "subscriptionType": "max",
        **changed,
    }


#: What the client's help has to name for a run to be started (``claude_code.OPTIONS``).
CLAUDE_HELP = """Usage: claude [options] [command] [prompt]

Options:
  --allowedTools, --allowed-tools <tools...>  Tool names to allow
  --disable-slash-commands                    Disable all skills
  --disallowedTools, --disallowed-tools <t>   Tool names to deny
  --mcp-config <configs...>                   Load MCP servers from JSON files
  --model <model>                             Model for the session
  --no-session-persistence                    Sessions are not saved
  --output-format <format>                    "text", "json" or "stream-json"
  --permission-mode <mode>                    Permission mode of the session
  --permission-prompts <how>                  Who answers a permission prompt
  -p, --print                                 Print the response and exit
  --restricted                                Start without the person's setup
  --safe-mode                                 Start without hooks and plugins
  --setting-sources <sources>                 Which settings are loaded
  --strict-mcp-config                         Only the servers of --mcp-config
  --tools <tools...>                          The built-in tools of the session
  --verbose                                   Every event
"""


def claude(directory: Path, run: dict[str, Any] | None = None, **more: Any) -> Path:
    """A stand-in for Claude Code that is signed in and answers a run as ``run`` says."""
    answered = run or {
        "out": [claude_init(), claude_assistant(), claude_result()],
    }
    rules = [
        {"when": ["--version"], "out": ["2.1.336 (Claude Code)"]},
        {"when": ["--help"], "out": CLAUDE_HELP.splitlines()},
        {"when": ["auth", "status", "--json"], "out": [claude_status()]},
        {"when": ["--print"], "reads": True, **answered},
    ]
    for rule in rules:
        rule.update(more.get(rule["when"][0].lstrip("-"), {}))
    return fake(directory, "claude", rules)


# --- Codex, as 0.173.0 prints with ``exec --json`` ------------------------------------------------

CODEX_HELP = """Run Codex non-interactively

Usage: codex exec [OPTIONS] [PROMPT]

Options:
  -c, --config <key=value>     Override a configuration value
      --enable <FEATURE>       Enable a feature (repeatable)
      --disable <FEATURE>      Disable a feature (repeatable)
      --strict-config          Fail on a setting this version does not know
  -m, --model <MODEL>          Model the agent should use
      --skip-git-repo-check    Allow running outside a Git repository
      --ephemeral              Run without persisting session files
      --ignore-user-config     Do not load $CODEX_HOME/config.toml
      --ignore-rules           Do not load execpolicy rules
      --json                   Print events to stdout as JSONL
"""


def codex_item(kind: str, **fields: Any) -> dict[str, Any]:
    return {"type": "item.completed", "item": {"id": "item_0", "type": kind, **fields}}


def codex_done() -> dict[str, Any]:
    return {
        "type": "turn.completed",
        "usage": {
            "input_tokens": 21,
            "cached_input_tokens": 5,
            "cache_write_input_tokens": 0,
            "output_tokens": 7,
            "reasoning_output_tokens": 2,
        },
    }


#: The shape of ``codex debug models --bundled`` 0.173.0, with the fields the adapter changes.
CODEX_CATALOG = {
    "models": [
        {
            "slug": "gpt-6.2-astra",
            "tool_mode": "code_mode_only",
            "multi_agent_version": "v2",
            "experimental_supported_tools": ["clock", "multi_agent_v2_in_code_mode"],
        },
        {"slug": "gpt-5.5", "multi_agent_version": "v2"},
    ]
}


def codex_shown(*namespaces: tuple[str, tuple[str, ...]], text: str = "") -> list[Any]:
    """What ``codex debug prompt-input`` prints: the model's tools, then its instructions."""
    tools: list[dict[str, Any]] = []
    for space, names in namespaces:
        functions = [{"type": "function", "name": name} for name in names]
        # A namespace of no name: tools of their own, as a model without code mode has them.
        tools += [{"type": "namespace", "name": space, "tools": functions}] if space else functions
    return [
        {"type": "additional_tools", "role": "developer", "tools": tools},
        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": text}]},
    ]


#: What a run's model is shown with the catalog of a run (Codex 0.173.0, ``gpt-6.2-astra``).
CODEX_SHOWN = codex_shown(("functions", ("exec", "wait", "request_user_input")))

CODEX_STARTED = {"type": "thread.started", "thread_id": "01a23d97-b811-7312-9db1-fc08896df2c9"}
CODEX_TURN = {"type": "turn.started"}


def codex_account(**changed: Any) -> dict[str, Any]:
    """What the client's app server answers to ``account/read`` for a ChatGPT login.

    The form is the client's own schema (0.173.0, ``app-server
    generate-json-schema``), not an observation: a ChatGPT login was not
    answered offline. ``workspaceRouting`` is of the experimental schema
    (``--experimental``), sent to a client that asked for that part when it
    started (``capabilities.experimentalApi``); the stand-in leaves it out
    otherwise (``experimental``).
    """
    account = {"type": "chatgpt", "email": EMAIL, "planType": "pro", **changed}
    return {
        "result": {
            "account": account,
            "userId": "user-1",
            "requiresOpenaiAuth": True,
            "workspaceRouting": {
                "accountRoutingOverride": "NO_CONSTRAINT",
                "backendOrigin": "https://chatgpt.example",
                "chatgptAccountId": ORGANIZATION,
            },
        }
    }


def codex_answers(account: dict[str, Any]) -> dict[str, Any]:
    """The app server's answers: to ``initialize`` as it answers it, and ``account`` to the
    question which account the login is."""
    return {"1": CODEX_INITIALIZED, "2": account}


#: What the app server answers to ``initialize``, in the form of 0.173.0's schema
#: (``InitializeResponse``: four fields, all required).
CODEX_INITIALIZED = {
    "result": {
        "codexHome": "/home/someone/.codex",
        "userAgent": "agent-router/0.173.0",
        "platformFamily": "unix",
        "platformOs": "linux",
    }
}


def codex(directory: Path, run: dict[str, Any] | None = None, **more: Any) -> Path:
    """A stand-in for Codex that is signed in, has a sandbox and answers a run as ``run`` says."""
    answered = run or {
        "out": [
            CODEX_STARTED,
            CODEX_TURN,
            codex_item("agent_message", text="It is done."),
            codex_done(),
        ],
    }
    rules = [
        {"when": ["--version"], "out": ["codex-cli 0.173.0"]},
        {"when": ["exec", "--help"], "out": CODEX_HELP.splitlines()},
        {"when": ["login", "status"], "err": "Logged in using ChatGPT"},
        {
            "name": "account",
            "when": ["app-server"],
            "answers": {"1": CODEX_INITIALIZED, "2": codex_account()},
            # The workspace is said in the protocol's experimental part alone (0.173.0).
            "experimental": ["workspaceRouting"],
        },
        # A sandbox that works: the command sees what it may, and says so.
        {"when": ["sandbox"], "out": ["seen-{word}"], "found": {"word": r"echo seen-([0-9a-f]+)"}},
        {"when": ["mcp", "list"], "out": ["[]"]},
        {"name": "get", "when": ["mcp", "get"], "out": ["{}"]},
        {"name": "models", "when": ["debug", "models"], "out": [CODEX_CATALOG]},
        {"name": "shown", "when": ["debug", "prompt-input"], "out": [CODEX_SHOWN]},
        {"when": ["exec", "--json"], "reads": True, **answered},
    ]
    for rule in rules:
        rule.update(more.get(rule.pop("name", rule["when"][0].lstrip("-")), {}))
    return fake(directory, "codex", rules)
