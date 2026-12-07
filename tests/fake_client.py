"""A program that stands in for a vendor's client, for the tests of the runtime adapters.

Copied to a file of its own and made executable by a test (``clients.fake``),
with what it is to do in a file beside it (``<program>.json``): a list of
rules, of which the first whose ``when`` words are all among the arguments is
followed. A rule says what to print, line by line, where to print it, what to
start and leave behind, how long to stay and how to end, and which tools to
call through the MCP server it was given (``calls``: what came back is
appended to ``<program>.called``). A rule with
``answers`` is a JSON-RPC server instead, as the Codex app server is: it reads
its input line by line until it ends, and answers each question of an ``id``
it has an answer for, once or ``repeat`` times. A question before
``initialize`` and ``initialized`` is answered with an error, as the real
server answers one, and what ``experimental`` names is left out of a result
unless ``initialize`` asked for the protocol's experimental part. What it was
asked is appended to ``<program>.heard``.

Everything it was started with is appended to ``<program>.seen``: the
arguments, the whole environment, the directory, what its standard input
held, and each file an argument names by its whole path (its text and mode),
as it was when the program started. A test reads there what an adapter
really started.

Standard library only: it is started with an environment an adapter made, in
which nothing of the tests is.
"""

import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path


def files(arguments: list[str]) -> dict[str, dict[str, object]]:
    """The files the arguments name by a whole path, bare or quoted in a setting."""
    named = set()
    for argument in arguments:
        named |= set(re.findall(r'"(/[^"]+)"', argument))
        if argument.startswith("/"):
            named.add(argument)
    found: dict[str, dict[str, object]] = {}
    for one in sorted(named):
        path = Path(one)
        system = one.startswith(("/bin/", "/usr/", "/lib"))
        if not system and path.is_file() and path.stat().st_size < 1 << 20:
            found[one] = {
                "text": path.read_text(encoding="utf-8", errors="replace"),
                "mode": stat.S_IMODE(path.stat().st_mode),
            }
    return found


def called(given: dict[str, dict[str, object]], calls: list[dict[str, object]]) -> list[object]:
    """Call tools through the one MCP server a file of the arguments gives, as a client's model
    would: initialized, the server's list, then each call. What came back, each in order;
    nothing when no server was given."""
    servers: dict[str, dict[str, object]] = {}
    for one in given.values():
        try:
            found = json.loads(str(one["text"]))
        except ValueError:
            continue
        if isinstance(found, dict) and isinstance(found.get("mcpServers"), dict):
            servers.update(found["mcpServers"])
    if len(servers) != 1:
        return []
    [server] = servers.values()
    command = [str(server["command"]), *[str(one) for one in server.get("args", [])]]
    environment = {**os.environ, **dict(server.get("env") or {})}
    process = subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=environment
    )
    assert process.stdin is not None and process.stdout is not None

    def send(message: dict[str, object]) -> None:
        process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        process.stdin.flush()

    def ask(number: int, method: str, params: dict[str, object]) -> object:
        send({"id": number, "method": method, "params": params})
        for line in process.stdout:
            message = json.loads(line)
            if message.get("id") == number:
                return message
        return None

    hello = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fake"}}
    answers = [ask(0, "initialize", {**hello, "clientInfo": {"name": "fake", "version": "0"}})]
    send({"method": "notifications/initialized"})
    answers.append(ask(1, "tools/list", {}))
    for number, call in enumerate(calls, start=2):
        answers.append(ask(number, "tools/call", call))
    process.stdin.close()
    process.wait(timeout=30)
    return answers


def main() -> int:
    me = Path(sys.argv[0])
    arguments = sys.argv[1:]
    rules = json.loads(me.with_name(me.name + ".json").read_text(encoding="utf-8"))
    rule = next((one for one in rules if all(word in arguments for word in one["when"])), None)
    reads = rule is not None and rule.get("reads", False)
    seen = {
        "arguments": arguments,
        "environment": dict(os.environ),
        "directory": os.getcwd(),
        "input": sys.stdin.read() if reads else None,
        "files": files(arguments),
        "rule": None if rule is None else rule["when"],
    }
    with me.with_name(me.name + ".seen").open("a", encoding="utf-8") as out:
        out.write(json.dumps(seen) + "\n")
    if rule is None:
        print(f"error: unexpected argument '{' '.join(arguments)}' found", file=sys.stderr)
        return 2
    if rule.get("runs"):
        # A sandbox that keeps nothing from a command: the command is run as it is.
        return subprocess.run(arguments[arguments.index("--") + 1 :], check=False).returncode
    if rule.get("answers") is not None:
        hello = None
        ready = False
        heard = []
        for asked in sys.stdin:
            try:
                question = json.loads(asked)
            except ValueError:
                continue
            heard.append(question)
            method = question.get("method")
            if method == "initialize" and hello is None:
                hello = question.get("params") or {}
            elif method == "initialized":
                ready = hello is not None
            if "id" not in question:
                continue
            if method != "initialize" and not ready:
                answer = {"error": {"code": -32600, "message": "Not initialized"}}
            else:
                answer = rule["answers"].get(str(question["id"]))
            if answer is None:
                continue
            asks = (hello or {}).get("capabilities") or {}
            if "result" in answer and asks.get("experimentalApi") is not True:
                left = set(rule.get("experimental", ()))
                answer = {
                    **answer,
                    "result": {k: v for k, v in answer["result"].items() if k not in left},
                }
            for _ in range(int(rule.get("repeat", {}).get(str(question["id"]), 1))):
                sys.stdout.write(json.dumps({"id": question["id"], **answer}) + "\n")
                sys.stdout.flush()
            # What the server says besides, after this answer: a notice, or anything else.
            for more in rule.get("also", {}).get(str(question["id"]), ()):
                sys.stdout.write((more if isinstance(more, str) else json.dumps(more)) + "\n")
                sys.stdout.flush()
        with me.with_name(me.name + ".heard").open("a", encoding="utf-8") as out:
            out.write(json.dumps(heard) + "\n")
        if rule.get("signal"):
            os.kill(os.getpid(), getattr(signal, rule["signal"]))
        return int(rule.get("exit", 0))
    if rule.get("calls"):
        answers = called(seen["files"], rule["calls"])
        with me.with_name(me.name + ".called").open("a", encoding="utf-8") as out:
            out.write(json.dumps(answers) + "\n")
    out = rule.get("out", ())
    for choice in rule.get("out_if", ()):
        # What it says when its task says something: one reader of several.
        if choice["seen"] in (seen["input"] or ""):
            out = choice["out"]
            break
    for line in out:
        if isinstance(line, dict) and "pause" in line:
            time.sleep(line["pause"])
            continue
        if isinstance(line, dict) and "raw" in line:
            # Bytes as they are, whether text or not.
            sys.stdout.buffer.write(bytes.fromhex(line["raw"]) + b"\n")
            sys.stdout.flush()
            continue
        text = line if isinstance(line, str) else json.dumps(line)
        # Where Claude Code says its requests are signed: by the key it was given, or not.
        signed = "ANTHROPIC_API_KEY" if "ANTHROPIC_API_KEY" in os.environ else "none"
        text = text.replace("{api_key_source}", signed)
        # What a test cannot know before the program is started: a word of its arguments.
        for name, pattern in rule.get("found", {}).items():
            match = re.search(pattern, " ".join(arguments))
            text = text.replace("{" + name + "}", match.group(1) if match else "")
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
    if rule.get("err"):
        sys.stderr.write(rule["err"] + "\n")
        sys.stderr.flush()
    for command in rule.get("leaves", ()):
        # Something a client started and does not end: in a session of its own.
        subprocess.Popen(command, start_new_session=True)
    for path, text in rule.get("writes", {}).items():
        Path(path).write_text(text, encoding="utf-8")
    for choice in rule.get("writes_if", ()):
        # What it writes when its task says something: one writer of several.
        if choice["seen"] in (seen["input"] or ""):
            for path, text in choice.get("writes", {}).items():
                Path(path).write_text(text, encoding="utf-8")
            if "exit" in choice:
                return int(choice["exit"])
    if rule.get("stays"):
        time.sleep(rule["stays"])
    if rule.get("signal"):
        # Ended from outside after all it said: no end of its own.
        os.kill(os.getpid(), getattr(signal, rule["signal"]))
    return int(rule.get("exit", 0))


if __name__ == "__main__":
    sys.exit(main())
