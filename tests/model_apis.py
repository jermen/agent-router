"""Stand-ins for the two model APIs a vendor's client talks to, for ``test_runtime_live.py``.

Served on a loopback port of this machine and gone with the test. They
answer as little as a client needs to finish a turn: no model is behind
them, and nothing a client sends leaves this process.

A stand-in is given a script: one entry for each request a client makes for
a turn of the model, in order, and "It is done." once the script is used up.
An entry is one of

* ``{"say": text}``: the model's answer, as text. With ``"model": name`` the
  API says another model answered;
* ``{"call": [tool, input]}``: the model asks for a tool;
* ``{"custom": [tool, text]}``: (Responses only) the model asks for a tool that takes
  text, Codex's ``exec`` among them, in ``"namespace"`` when one is given;
* ``{"status": 401, "body": {...}}``: the API refuses the request;
* ``{"hang": True}``: the API starts an answer and never ends it;
* ``{"failed": message}``: (Responses only) the answer ends as a failure.

What arrived is kept: ``requests`` (what each request said of itself) and
``bodies`` (each as it was sent).
"""

from __future__ import annotations

import contextlib
import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

DONE = "It is done."


@dataclass
class Api:
    script: list[dict[str, Any]]
    url: str = ""
    requests: list[dict[str, Any]] = field(default_factory=list)
    bodies: list[bytes] = field(default_factory=list)
    #: Set when the test is over: an answer that hangs ends then.
    over: threading.Event = field(default_factory=threading.Event)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    turns: int = 0

    def turn(self) -> dict[str, Any]:
        with self._lock:
            self.turns += 1
            return self.script.pop(0) if self.script else {"say": DONE}

    def said(self, text: str) -> bool:
        """Whether any request held ``text``."""
        return any(text.encode() in body for body in self.bodies)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    api: Api

    def log_message(self, *args: Any) -> None:
        pass

    def answer(self, status: int, body: Any, headers: dict[str, str] | None = None) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)

    def stream(self, headers: dict[str, str] | None = None) -> None:
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.send_header("connection", "close")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.close_connection = True

    def event(self, name: str, data: Any) -> None:
        self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
        self.wfile.flush()

    def read(self) -> dict[str, Any]:
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        self.api.bodies.append(raw)
        try:
            body = json.loads(raw)
        except ValueError:
            body = {}
        return body if isinstance(body, dict) else {}

    def do_GET(self) -> None:
        self.api.requests.append({"method": "GET", "path": self.path})
        self.answer(404, {"type": "error", "error": {"type": "not_found_error", "message": "no"}})


class _Messages(_Handler):
    """The Messages API, as far as Claude Code needs it."""

    def do_POST(self) -> None:
        body = self.read()
        self.api.requests.append(
            {
                "method": "POST",
                "path": self.path,
                "model": body.get("model"),
                "tools": sorted(tool.get("name", "") for tool in body.get("tools", [])),
                "auth": sorted(
                    name.lower()
                    for name in self.headers
                    if name.lower() in ("x-api-key", "authorization")
                ),
                "last": json.dumps(body.get("messages", [{}])[-1]),
            }
        )
        if not self.path.startswith("/v1/messages") or "count_tokens" in self.path:
            self.answer(200, {"input_tokens": 12})
            return
        turn = self.api.turn()
        if "status" in turn:
            self.answer(turn["status"], turn["body"], turn.get("headers"))
            return
        model = turn.get("model") or body.get("model", "mock")
        usage = {
            "input_tokens": 21,
            "output_tokens": 7,
            "cache_read_input_tokens": 5,
            "cache_creation_input_tokens": 3,
        }
        if not body.get("stream"):
            self.answer(
                200,
                {
                    "id": "msg_standin",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [{"type": "text", "text": turn.get("say", DONE)}],
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": usage,
                },
            )
            return
        self.stream()
        self.event(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": f"msg_standin_{self.api.turns}",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": dict(usage, output_tokens=1),
                },
            },
        )
        if turn.get("hang"):
            self.api.over.wait(600)
            return
        if "call" in turn:
            name, given = turn["call"]
            block = {"type": "tool_use", "id": f"toolu_standin_{self.api.turns}", "name": name}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(given)}
            stop = "tool_use"
            block["input"] = {}
        else:
            block = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": turn.get("say", DONE)}
            stop = "end_turn"
        self.event(
            "content_block_start",
            {"type": "content_block_start", "index": 0, "content_block": block},
        )
        self.event(
            "content_block_delta", {"type": "content_block_delta", "index": 0, "delta": delta}
        )
        self.event("content_block_stop", {"type": "content_block_stop", "index": 0})
        self.event(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop, "stop_sequence": None},
                "usage": {"output_tokens": 7},
            },
        )
        self.event("message_stop", {"type": "message_stop"})


class _Responses(_Handler):
    """The Responses API, as far as Codex needs it."""

    def do_POST(self) -> None:
        body = self.read()
        tools = body.get("tools", [])
        self.api.requests.append(
            {
                "method": "POST",
                "path": self.path,
                "model": body.get("model"),
                "tools": sorted(str(tool.get("name") or tool.get("type")) for tool in tools),
                "auth": sorted(
                    name.lower() for name in self.headers if name.lower() == "authorization"
                ),
                "last": json.dumps(body.get("input", [{}])[-1]),
            }
        )
        if "responses" not in self.path:
            self.answer(404, {"error": {"message": "no", "type": "not_found"}})
            return
        turn = self.api.turn()
        if "status" in turn:
            self.answer(turn["status"], turn["body"], turn.get("headers"))
            return
        model = turn.get("model") or body.get("model", "mock")
        identity = f"resp_standin_{self.api.turns}"
        if "call" in turn:
            name, given = turn["call"]
            item = {
                "type": "function_call",
                "call_id": f"call_standin_{self.api.turns}",
                "name": name,
                "arguments": json.dumps(given),
            }
        elif "custom" in turn:
            name, text = turn["custom"]
            item = {
                "type": "custom_tool_call",
                "call_id": f"call_standin_{self.api.turns}",
                "name": name,
                "input": text,
                **({"namespace": turn["namespace"]} if "namespace" in turn else {}),
            }
        else:
            item = {
                "type": "message",
                "role": "assistant",
                "id": f"msg_standin_{self.api.turns}",
                "content": [{"type": "output_text", "text": turn.get("say", DONE)}],
            }
        usage = {
            "input_tokens": 21,
            "input_tokens_details": {"cached_tokens": 5},
            "output_tokens": 7,
            "output_tokens_details": {"reasoning_tokens": 2},
            "total_tokens": 28,
        }
        self.stream({"OpenAI-Model": model} if turn.get("model") else None)
        self.event("response.created", {"type": "response.created", "response": {"id": identity}})
        if turn.get("hang"):
            self.api.over.wait(600)
            return
        self.event("response.output_item.done", {"type": "response.output_item.done", "item": item})
        if "failed" in turn:
            failure = {"code": "server_error", "message": turn["failed"]}
            self.event(
                "response.failed",
                {"type": "response.failed", "response": {"id": identity, "error": failure}},
            )
            return
        self.event(
            "response.completed",
            {
                "type": "response.completed",
                "response": {"id": identity, "model": model, "usage": usage},
            },
        )


@contextlib.contextmanager
def _served(handler: type[_Handler], script: list[dict[str, Any]]) -> Iterator[Api]:
    api = Api(script=list(script))
    bound = type("Bound", (handler,), {"api": api})
    server = ThreadingHTTPServer(("127.0.0.1", 0), bound)
    server.daemon_threads = True
    api.url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield api
    finally:
        api.over.set()
        server.shutdown()
        server.server_close()
        thread.join(5)


def messages(*script: dict[str, Any]) -> contextlib.AbstractContextManager[Api]:
    """A stand-in for the Messages API. ``url`` is what ``ANTHROPIC_BASE_URL`` would be."""
    return _served(_Messages, list(script))


def responses(*script: dict[str, Any]) -> contextlib.AbstractContextManager[Api]:
    """A stand-in for the Responses API. The base of the API is ``url + "/v1"``."""
    return _served(_Responses, list(script))
