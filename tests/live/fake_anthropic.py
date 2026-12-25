"""A stand-in for the Claude Messages API, so the live suite can run in CI without a key or a bill.

It plays a model that solves tests/live/shipping_note.yaml: list the inbox, read the email, post the order
number in #support, then stop. It also rejects requests the way Claude Opus 5.5 does (sampling parameters,
disabled or budgeted thinking, forced tool choice, unanswered tool calls, edited thinking blocks), so a
framework that would break on the real model breaks here first. Replies come back as JSON or as a stream,
whichever the request asks for, and start with a thinking block like the real model's.

It is not a full emulation: it only knows this one task. Real-model runs are still the final word.
"""

from __future__ import annotations

import base64
import json
import os
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,128}$")


class APIError(Exception):
    def __init__(self, message: str, status: int = 400, kind: str = "invalid_request_error"):
        super().__init__(message)
        self.status, self.kind = status, kind


def _blocks(content: Any) -> list[dict]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content or [] if isinstance(b, dict)]


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") if b.get("type") == "text" else json.dumps(b) for b in _blocks(content))


class FakeClaude:
    """Start with ``FakeClaude().start()``; ``url`` is the base URL to give the SDKs."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.errors: list[str] = []          # every 400 we sent, for the test's failure message
        self.dropped_thinking = 0            # replies whose thinking block the framework didn't send back
        self._signatures: set[str] = set()
        self._threads: dict[str, dict] = {}  # reply id -> the request fields and whole conversation up to that reply
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None

    # -- server --------------------------------------------------------------------------------
    @property
    def url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def start(self) -> "FakeClaude":
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:  # keep test output clean
                pass

            def _send(self, status: int, body: dict) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("request-id", f"req_{uuid.uuid4().hex[:12]}")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                if self.path.split("?")[0].rstrip("/").endswith("/v1/models"):
                    self._send(200, {"data": [{"type": "model", "id": "claude-opus-5-5", "display_name": "Claude Opus 5.5",
                                               "created_at": "2026-01-01T00:00:00Z"}], "has_more": False,
                                     "first_id": "claude-opus-5-5", "last_id": "claude-opus-5-5"})
                else:
                    self._send(404, {"type": "error", "error": {"type": "not_found_error", "message": self.path}})

            def do_POST(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                path = self.path.split("?")[0].rstrip("/")
                try:
                    body = json.loads(raw or b"{}")
                except ValueError:
                    return self._send(400, {"type": "error", "error": {"type": "invalid_request_error",
                                                                       "message": "body is not JSON"}})
                if path.endswith("/messages/count_tokens"):
                    return self._send(200, {"input_tokens": max(1, len(raw) // 4)})
                if not path.endswith("/messages"):  # some clients put /v1 in the base URL, some don't
                    return self._send(404, {"type": "error", "error": {"type": "not_found_error", "message": self.path}})
                try:
                    message = fake.respond(body)
                except APIError as e:
                    with fake._lock:
                        fake.errors.append(str(e))
                    return self._send(e.status, {"type": "error", "error": {"type": e.kind, "message": str(e)}})
                if body.get("stream"):
                    self._stream(message)
                else:
                    self._send(200, message)

            def _stream(self, message: dict) -> None:
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("cache-control", "no-cache")
                self.send_header("connection", "close")
                self.end_headers()
                self.close_connection = True

                def event(name: str, data: dict) -> None:
                    self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())

                head = {**message, "content": [], "stop_reason": None,
                        "usage": {**message["usage"], "output_tokens": 0}}
                event("message_start", {"type": "message_start", "message": head})
                for i, block in enumerate(message["content"]):
                    if block["type"] == "thinking":
                        event("content_block_start", {"type": "content_block_start", "index": i,
                                                      "content_block": {"type": "thinking", "thinking": "", "signature": ""}})
                        event("content_block_delta", {"type": "content_block_delta", "index": i,
                                                      "delta": {"type": "signature_delta", "signature": block["signature"]}})
                    elif block["type"] == "text":
                        event("content_block_start", {"type": "content_block_start", "index": i,
                                                      "content_block": {"type": "text", "text": ""}})
                        event("content_block_delta", {"type": "content_block_delta", "index": i,
                                                      "delta": {"type": "text_delta", "text": block["text"]}})
                    else:
                        event("content_block_start", {"type": "content_block_start", "index": i,
                                                      "content_block": {**block, "input": {}}})
                        event("content_block_delta", {"type": "content_block_delta", "index": i,
                                                      "delta": {"type": "input_json_delta",
                                                                "partial_json": json.dumps(block["input"])}})
                    event("content_block_stop", {"type": "content_block_stop", "index": i})
                event("message_delta", {"type": "message_delta",
                                        "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
                                        "usage": {"output_tokens": message["usage"]["output_tokens"]}})
                event("message_stop", {"type": "message_stop"})
                self.wfile.flush()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    # -- the model -----------------------------------------------------------------------------
    def respond(self, body: dict) -> dict:
        with self._lock:
            self.requests.append(body)
        body = self._with_thread_history(body)
        self._validate(body)
        tools = [t.get("name", "") for t in body.get("tools") or []]
        calls = self._calls(body["messages"])
        content: list[dict] = [self._thinking()]

        def tool(suffix: str) -> str | None:
            return next((n for n in tools if n.endswith(suffix)), None)

        def call(name: str, args: dict) -> dict:
            content.append({"type": "tool_use", "id": f"toolu_{uuid.uuid4().hex[:20]}", "name": name, "input": args})
            return self._message(body, content, "tool_use")

        list_inbox, read_email, post = tool("email_list_inbox"), tool("email_read_email"), tool("slack_post_message")
        if not (list_inbox and read_email and post):  # a side request (titles, summaries...): just answer
            content.append({"type": "text", "text": "OK."})
            return self._message(body, content, "end_turn")
        done = {name: result for name, result in calls}
        if list_inbox not in done:
            return call(list_inbox, {})
        if read_email not in done:
            ids = re.findall(r"""id\\*["']\s*:\s*\\*["']([\w.-]+)""", done[list_inbox])
            if not ids:
                raise APIError(f"fake model: no email id in the inbox listing: {done[list_inbox][:300]}")
            return call(read_email, {"email_id": ids[0]})
        if post not in done:
            order = re.search(r"order (\d+)", done[read_email])
            if not order:
                raise APIError(f"fake model: no order number in the email: {done[read_email][:300]}")
            return call(post, {"channel": "support", "text": f"Order {order.group(1)}: customer asking why it hasn't shipped."})
        summary = "Posted the order number in #support."
        finish = next((t for t in body.get("tools") or [] if t.get("name") in ("submit", "final_answer", "finish")), None)
        if finish and finish["name"] not in done:  # frameworks that end the loop with a tool call (DSPy, smolagents)
            props = (finish.get("input_schema") or {}).get("properties") or {}
            return call(finish["name"], {k: summary if (v or {}).get("type", "string") == "string" else None
                                         for k, v in props.items()})
        content.append({"type": "text", "text": summary})
        return self._message(body, content, "end_turn")

    def _with_thread_history(self, body: dict) -> dict:
        """Message threads (the SDK's tool runner uses them): a ``continue`` request sends only the new messages,
        and the server prepends the history it kept."""
        thread = body.get("thread")
        if not isinstance(thread, dict) or thread.get("type") != "continue":
            return body
        with self._lock:
            history = self._threads.get(thread.get("previous_message_id", ""))
        if history is None:
            raise APIError("thread not found", status=404, kind="not_found_error")
        kept = {k: v for k, v in history.items() if k not in body}  # tools, system... unless sent again
        return {**kept, **body, "messages": history["messages"] + list(body.get("messages") or [])}

    def _thinking(self) -> dict:
        sig = base64.b64encode(os.urandom(48)).decode()  # real signatures are base64 too; some SDKs round-trip them
        with self._lock:
            self._signatures.add(sig)
        return {"type": "thinking", "thinking": "", "signature": sig}

    def _message(self, body: dict, content: list[dict], stop: str) -> dict:
        msg_id = f"msg_{uuid.uuid4().hex[:20]}"
        if isinstance(body.get("thread"), dict):
            with self._lock:
                self._threads[msg_id] = {**{k: v for k, v in body.items() if k not in ("thread", "stream")},
                                         "messages": [*body["messages"], {"role": "assistant", "content": content}]}
        return {"id": msg_id, "type": "message", "role": "assistant",
                "model": body.get("model", "claude-opus-5-5"), "content": content, "stop_reason": stop,
                "stop_sequence": None, "usage": {"input_tokens": 100, "output_tokens": 20,
                                                 "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}

    @staticmethod
    def _calls(messages: list[dict]) -> list[tuple[str, str]]:
        """``(tool name, result text)`` for every answered tool call, in order."""
        names: dict[str, str] = {}
        out = []
        said: list[str] = []  # tools named in the last assistant text (frameworks that replay calls as text)
        for m in messages:
            if m.get("role") == "assistant":
                prose = "\n".join(b.get("text", "") for b in _blocks(m.get("content")) if b.get("type") == "text")
                said = re.findall(r"""['"]name['"]\s*:\s*['"]([\w-]+)['"]""", prose)
            elif m.get("role") == "user" and said:
                text = _text(m.get("content"))
                if "Observation" in text:
                    out.extend((name, text) for name in said)
                said = []
            for b in _blocks(m.get("content")):
                if b.get("type") == "tool_use":
                    names[b["id"]] = b["name"]
                elif b.get("type") == "tool_result" and b.get("tool_use_id") in names:
                    out.append((names[b["tool_use_id"]], _text(b.get("content", ""))))
        return out

    def _validate(self, body: dict) -> None:
        if not body.get("model"):
            raise APIError("model: Field required")
        if not isinstance(body.get("max_tokens"), int) or not 1 <= body["max_tokens"] <= 128_000:
            raise APIError(f"max_tokens: must be an integer from 1 to 128000, got {body.get('max_tokens')!r}")
        for p in ("temperature", "top_p", "top_k"):
            if body.get(p) is not None:
                raise APIError(f"{p}: this model does not support sampling parameters")
        thinking = body.get("thinking")
        if isinstance(thinking, dict) and thinking.get("type") not in (None, "adaptive"):
            raise APIError(f"thinking.type: {thinking.get('type')!r} is not supported on this model; use 'adaptive' or omit it")
        choice = body.get("tool_choice")
        if isinstance(choice, dict) and choice.get("type") in ("any", "tool"):
            raise APIError(f"tool_choice.type: {choice['type']!r} is not supported on this model; use 'auto'")
        for t in body.get("tools") or []:
            if "name" in t and not NAME_RE.match(t["name"]):
                raise APIError(f"tools: name {t['name']!r} must match {NAME_RE.pattern}")
            if "input_schema" in t and (t["input_schema"] or {}).get("type") != "object":
                raise APIError(f"tools.{t.get('name')}.input_schema.type: must be 'object'")
        messages = body.get("messages")
        if not messages:
            raise APIError("messages: at least one message is required")
        pending: set[str] = set()
        for i, m in enumerate(messages):
            role, blocks = m.get("role"), _blocks(m.get("content"))
            if role == "system":  # mid-conversation system messages (per-message effort, clear_at...)
                continue
            if role not in ("user", "assistant"):
                raise APIError(f"messages.{i}.role: must be 'user', 'assistant' or 'system'")
            if role == "user":
                answered = {b.get("tool_use_id") for b in blocks if b.get("type") == "tool_result"}
                if pending - answered:
                    raise APIError(f"messages.{i}: tool_use ids were found without tool_result blocks "
                                   f"immediately after: {sorted(pending - answered)}")
                if answered - pending:
                    raise APIError(f"messages.{i}: unexpected tool_use_id in tool_result blocks: {sorted(answered - pending)}")
                pending = set()
            else:
                if pending:
                    raise APIError(f"messages.{i}: tool_use ids were found without tool_result blocks immediately after")
                pending = {b["id"] for b in blocks if b.get("type") == "tool_use"}
                thinking = [b for b in blocks if b.get("type") == "thinking"]
                if blocks and not thinking and any(b.get("type") == "tool_use" for b in blocks):
                    with self._lock:
                        self.dropped_thinking += 1
                for b in thinking:
                    if b.get("signature") not in self._signatures:
                        raise APIError(f"messages.{i}: thinking block signature is invalid (was it edited?)")
        if pending:
            raise APIError("the last assistant message has tool_use blocks; send their tool_result blocks next")
