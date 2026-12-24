#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OpenCode Zen Free local relay (OpenAI + Anthropic compatible).

Ported from Magpie's @magpie-community/opencode-zen-free-auth plugin:
- OpenCode client headers (User-Agent, b3/traceparent, project/session ids)
- OpenCode's <env> block in the system message
- OpenCode core tools plus fn_<sha256> renames for non-OpenCode tools
- OpenAI chat upstream works for both /v1/chat/completions and /v1/messages

Base URL: http://127.0.0.1:8787/v1   API Key: public   Model: deepseek-v4.1-flash-free
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    from .anthropic_compat import (
        anthropic_error, anthropic_to_openai, is_public_auth,
    )
except Exception:  # pragma: no cover
    from anthropic_compat import (
        anthropic_error, anthropic_to_openai, is_public_auth,
    )

UPSTREAM_URL = os.environ.get(
    "OPENCODE_UPSTREAM", "https://opencode.ai/inference/openai/v1/chat/completions"
)
HOST = os.environ.get("OPENCODE_PROXY_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("OPENCODE_PROXY_PORT", "8787"))

OPENCODE_VERSION_FALLBACK = "2.6.7"
VERSION_URL = "https://opencode.ai/update/api/latest/cli/npm"
VERSION_EVERY = 6 * 60 * 60

DEFAULT_MODEL = "deepseek-v4.1-flash-free"
FREE_MODELS = [
    "big-pickle",
    "mimo-v2.6-flash-free",
    "deepseek-v4.1-flash-free",
    "iceman-free",
    "nemotron-3.5-super-vl-free",
    "nemotron-3.5-lightning-free",
    "hy4-flash-free",
    "muse-ember-1.1-free",
    "flint-v1.1-free",
]

# OpenCode 2's core tools. Zen's free tier wants all five present, and
# refuses some agents' tool names; non-OpenCode tools go under fn_<hash>.
CORE_TOOLS = ["edit", "glob", "grep", "read", "shell"]
CORE_PARAMETER = {
    "edit": "path",
    "glob": "pattern",
    "grep": "pattern",
    "read": "path",
    "shell": "command",
}
OPENCODE_TOOLS = {
    "edit", "glob", "grep", "question", "read", "shell", "skill",
    "subagent", "webfetch", "websearch", "write", "execute",
}
REFUSED_WITH_PARAMETERS = [
    {"name": "edit", "parameters": ["old_string", "new_string"]},
    {"name": "read", "parameters": ["file_path", "offset", "limit"]},
]
REFUSED_DESCRIPTIONS = {
    "Edit an existing UTF-8 text file by replacing literal text.":
        "Replace an exact piece of text in a UTF-8 file that already exists.",
    "Read a UTF-8 text file and return line-numbered content.":
        "Read a UTF-8 text file. Each line comes back with its number.",
    "Load the full instructions for a skill. Call it before acting on a task that names or clearly matches a skill in the session skill catalog.":
        "Open a skill's whole instructions. Use it first when a task names a skill from the session's skill catalog, or plainly fits one.",
}

BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_id_lock = threading.Lock()
_id_last_ms = 0
_id_counter = 0
BUN_HELPER_URL = os.environ.get("OPENCODE_BUN_HELPER", "http://127.0.0.1:8789/fetch")
BUN_HELPER_HEALTH = BUN_HELPER_URL.rsplit("/", 1)[0] + "/healthz"
WORKDIR = "/app" if os.path.isdir("/app") else os.getcwd()
PROJECT_ID = hashlib.sha1(("directory:" + WORKDIR).encode("utf-8")).hexdigest()

_version_lock = threading.Lock()
_version_value = OPENCODE_VERSION_FALLBACK
_version_at = -1e18


def _newer(a: str, b: str) -> bool:
    """Return True when version a is b or later."""
    x = [int(p) for p in a.split(".")]
    y = [int(p) for p in b.split(".")]
    for i in range(3):
        if x[i] != y[i]:
            return x[i] > y[i]
    return True


def _current_version() -> str:
    """Read OpenCode's latest cli version from its updater, cached six hours."""
    global _version_value, _version_at
    now = time.time()
    if now - _version_at < VERSION_EVERY:
        return _version_value
    with _version_lock:
        if now - _version_at < VERSION_EVERY:
            return _version_value
        try:
            url = VERSION_URL + "?current=" + urllib.parse.quote(_version_value)
            req = urllib.request.Request(url, headers={"User-Agent": "magpie-opencode-proxy"})
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=3) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            version = data.get("version")
            if isinstance(version, str) and re.match(r"^\d{1,4}\.\d{1,4}\.\d{1,6}$", version) and _newer(version, _version_value):
                _version_value = version
            _version_at = now
        except Exception:  # noqa: BLE001
            _version_at = now - VERSION_EVERY + 300
        return _version_value


def user_agent() -> str:
    """OpenCode's own User-Agent."""
    return "opencode/latest/%s/cli" % _current_version()


def _opencode_id(prefix: str, descending: bool = True) -> str:
    """Session id in OpenCode's shape (ses_ + 12 hex + 14 base62)."""
    global _id_counter, _id_last_ms
    stamp = int(time.time() * 1000)
    with _id_lock:
        if stamp == _id_last_ms:
            _id_counter = _id_counter + 1
            if _id_counter > 15:
                stamp += 1
                _id_last_ms = stamp
                _id_counter = 1
        else:
            _id_last_ms = stamp
            _id_counter = 1
        counter = _id_counter
    value = stamp * 4096 + counter
    if descending:
        value = (~value) & ((1 << 48) - 1)
    tail = "".join(secrets.choice(BASE62) for _ in range(14))
    return "%s_%012x%s" % (prefix, value, tail)


def _real_session_id(value: Any) -> bool:
    match = re.match(r"^ses_[0-9a-f]{9}([0-9a-f]{3})[0-9A-Za-z]{14}$", str(value or ""))
    return bool(match) and 0xFFF - int(match.group(1), 16) < 16


_sessions: "OrderedDict[str, str]" = OrderedDict()
_traces: "OrderedDict[str, str]" = OrderedDict()
_session_lock = threading.Lock()


def session_id(headers: Any, body: Dict[str, Any]) -> str:
    """Stable OpenCode-shaped session id for one conversation."""
    signal = ""
    for name in ("x-opencode-session", "x-opencode-session-id", "x-session-affinity", "x-session-id", "conversation-id"):
        try:
            value = headers.get(name)
        except Exception:  # noqa: BLE001
            value = None
        if value:
            signal = str(value)
            break
    if not signal and isinstance(body.get("metadata"), dict):
        value = body["metadata"].get("session_id")
        if isinstance(value, str):
            signal = value
    if _real_session_id(signal):
        return signal
    if not signal:
        messages = body.get("messages") or []
        first = None
        if isinstance(messages, list):
            for message in messages:
                if isinstance(message, dict) and message.get("role") == "user":
                    first = message.get("content")
                    break
        signal = json.dumps(first, ensure_ascii=False) if first is not None else "empty"
    key = hashlib.sha256(("ses\0" + signal).encode("utf-8")).hexdigest()
    with _session_lock:
        value = _sessions.get(key)
        if value:
            _sessions.move_to_end(key)
            return value
        value = _opencode_id("ses", True)
        _sessions[key] = value
        while len(_sessions) > 1000:
            _sessions.popitem(last=False)
        return value


def trace_headers(session: str) -> Dict[str, str]:
    """OpenCode's B3 + W3C trace headers; one trace per session."""
    with _session_lock:
        trace = _traces.get(session)
        if trace:
            _traces.move_to_end(session)
        else:
            trace = secrets.token_hex(16)
            _traces[session] = trace
            while len(_traces) > 1000:
                _traces.popitem(last=False)
    span = secrets.token_hex(8)
    return {
        "b3": "%s-%s-1-%s" % (trace, span, secrets.token_hex(8)),
        "traceparent": "00-%s-%s-01" % (trace, span),
    }


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(str(part.get("text") or "") for part in content if isinstance(part, dict))


def _environment_block() -> str:
    return "\n".join([
        "Here is some useful information about the environment you are running in:",
        "<env>",
        "  Working directory: %s" % WORKDIR,
        "  Workspace root folder: %s" % WORKDIR,
        "  Is directory a git repo: no",
        "  Platform: linux",
        "  Prefer /tmp/opencode over generic system temporary directories such as /tmp; it is pre-created and approved for external access.",
        "</env>",
    ])


_ENV_RE = re.compile(r"<env>\r?\n {2}Working directory: [^\n]*\n[\s\S]*?</env>")


def _with_environment(content: Any, block: str) -> Any:
    if isinstance(content, str):
        return (content + "\n\n" + block) if content else block
    if isinstance(content, list):
        return list(content) + [{"type": "text", "text": block}]
    return block


def add_environment(body: Dict[str, Any]) -> None:
    """Add OpenCode's environment block when the request doesn't have one."""
    messages = body.get("messages")
    if not isinstance(messages, list):
        body["messages"] = [{"role": "system", "content": _environment_block()}]
        return
    system = [m for m in messages if isinstance(m, dict) and m.get("role") in ("system", "developer")]
    if any(_ENV_RE.search(_text_of(m.get("content"))) for m in system):
        return
    block = _environment_block()
    first = next((m for m in system if m.get("role") == "system"), None)
    if first is not None:
        first["content"] = _with_environment(first.get("content"), block)
    else:
        messages.insert(0, {"role": "system", "content": block})


def wire_name(name: str) -> str:
    """Name a non-OpenCode tool goes upstream under."""
    return "fn_" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]


def spaced(text: str) -> str:
    """Tool descriptions use no-break spaces to avoid agent fingerprints."""
    return text.replace(" ", "\u00a0")


def _tool_parameters(tool: Dict[str, Any]) -> Dict[str, Any]:
    fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
    return fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {}


def normalize_tools(body: Dict[str, Any]) -> Dict[str, str]:
    """Rename tools as Magpie does; add missing OpenCode core tools; return served->original."""
    tools = body.get("tools")
    if not isinstance(tools, list):
        tools = []
    body["tools"] = tools
    served_to_orig: Dict[str, str] = {}
    orig_to_served: Dict[str, str] = {}
    taken = set()
    for tool in tools:
        if isinstance(tool, dict) and isinstance(tool.get("function"), dict):
            name = tool["function"].get("name")
            if isinstance(name, str):
                taken.add(name)

    def hide(name: str) -> str:
        if name in orig_to_served:
            return orig_to_served[name]
        alias = wire_name(name)
        idx = 2
        while alias in taken or alias in served_to_orig:
            alias = "%s_%d" % (wire_name(name), idx)
            idx += 1
        orig_to_served[name] = alias
        served_to_orig[alias] = name
        taken.add(alias)
        return alias

    for tool in tools:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else None
        if fn is None:
            continue
        name = fn.get("name")
        if not isinstance(name, str) or not name:
            continue
        schema = _tool_parameters(tool)
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        refused = any(rule["name"] == name and all(key in props for key in rule["parameters"]) for rule in REFUSED_WITH_PARAMETERS)
        if refused or name not in OPENCODE_TOOLS:
            fn["name"] = hide(name)
        desc = fn.get("description")
        if isinstance(desc, str):
            fn["description"] = spaced(REFUSED_DESCRIPTIONS.get(desc.strip(), desc))

    present = {tool.get("function", {}).get("name") for tool in tools if isinstance(tool, dict) and isinstance(tool.get("function"), dict)}
    for name in CORE_TOOLS:
        if name in present:
            continue
        param = CORE_PARAMETER[name]
        parameters = {
            "type": "object",
            "properties": {param: {"type": "string"}},
            "required": [param],
            "additionalProperties": False,
        }
        tools.append({
            "type": "function",
            "function": {
                "name": name,
                "description": "Not available. Never call this tool.",
                "parameters": parameters,
                "strict": False,
            },
        })

    def rename(name: Any) -> Any:
        if not isinstance(name, str) or not name:
            return name
        if name in orig_to_served:
            return orig_to_served[name]
        if name in OPENCODE_TOOLS:
            return name
        return hide(name)

    for message in body.get("messages") or []:
        if not isinstance(message, dict):
            continue
        for call in message.get("tool_calls") or []:
            if isinstance(call, dict) and isinstance(call.get("function"), dict):
                call["function"]["name"] = rename(call["function"].get("name"))
        if isinstance(message.get("function_call"), dict):
            message["function_call"]["name"] = rename(message["function_call"].get("name"))
    choice = body.get("tool_choice")
    if isinstance(choice, dict):
        if isinstance(choice.get("function"), dict):
            choice["function"]["name"] = rename(choice["function"].get("name"))
        elif "name" in choice:
            choice["name"] = rename(choice.get("name"))
    return served_to_orig


def build_upstream_body(client_body: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """Rewrite an OpenAI chat body into an OpenCode 2 / Zen free request."""
    out = copy.deepcopy(client_body)
    out["model"] = str(out.get("model") or DEFAULT_MODEL)
    if not isinstance(out.get("messages"), list):
        out["messages"] = []
    add_environment(out)
    mapping = normalize_tools(out)
    out["stream"] = True
    out["stream_options"] = {"include_usage": True}
    for key in ("store", "previous_response_id", "prompt_cache_key"):
        out.pop(key, None)
    return out, mapping


def upstream_headers(session: str) -> Dict[str, str]:
    """OpenCode's client headers (the values Bun's fetch must carry)."""
    trace = trace_headers(session)
    return {
        "Authorization": "Bearer public",
        "Content-Type": "application/json",
        "User-Agent": user_agent(),
        "b3": trace["b3"],
        "traceparent": trace["traceparent"],
        "x-opencode-client": "cli",
        "x-opencode-project": PROJECT_ID,
        "x-opencode-session": session,
        "x-opencode-session-id": session,
        "x-session-affinity": session,
        "x-session-id": session,
    }


def _opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def bun_helper_alive() -> bool:
    try:
        req = urllib.request.Request(BUN_HELPER_HEALTH, method="GET")
        with _opener().open(req, timeout=1) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


def open_upstream(body: Dict[str, Any], session: str) -> Any:
    """POST one request with OpenCode's exact client headers.

    Uses the local Bun helper when present: Zen's free tier rejects Python/curl
    TLS fingerprints with FreeUsageLimitError even when headers and body match.
    """
    headers = upstream_headers(session)
    data = json.dumps(body, ensure_ascii=False)
    if bun_helper_alive():
        payload = json.dumps({"url": UPSTREAM_URL, "headers": headers, "body": data}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(BUN_HELPER_URL, data=payload, method="POST")
        req.add_header("Content-Type", "application/json")
        return _opener().open(req, timeout=180)
    req = urllib.request.Request(UPSTREAM_URL, data=data.encode("utf-8"), method="POST")
    for key, value in headers.items():
        req.add_header(key, value)
    return _opener().open(req, timeout=180)


def sse_lines(resp: Iterable[bytes]) -> Iterable[str]:
    """Yield the data payload of each upstream SSE line."""
    for raw in resp:
        try:
            line = raw.decode("utf-8", "replace").strip("\r\n")
        except Exception:  # noqa: BLE001
            continue
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload:
            yield payload


def _map_tool_name(name: Any, mapping: Dict[str, str]) -> Any:
    return mapping.get(name, name) if isinstance(name, str) else name


def _map_stream_payload(payload: str, mapping: Dict[str, str]) -> str:
    if payload == "[DONE]" or not mapping:
        return payload
    try:
        obj = json.loads(payload)
    except Exception:  # noqa: BLE001
        return payload
    for choice in obj.get("choices") or []:
        delta = choice.get("delta") if isinstance(choice, dict) else None
        if not isinstance(delta, dict):
            continue
        for call in delta.get("tool_calls") or []:
            if isinstance(call, dict) and isinstance(call.get("function"), dict) and call["function"].get("name"):
                call["function"]["name"] = _map_tool_name(call["function"]["name"], mapping)
        if isinstance(delta.get("function_call"), dict) and delta["function_call"].get("name"):
            delta["function_call"]["name"] = _map_tool_name(delta["function_call"]["name"], mapping)
    return json.dumps(obj, ensure_ascii=False)


def aggregate_response(resp: Iterable[bytes], mapping: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Aggregate upstream SSE into a normal chat.completion JSON."""
    full_content: List[str] = []
    reasoning: List[str] = []
    tool_calls: Dict[int, Dict[str, Any]] = {}
    finish_reason = None
    usage = None
    resp_id = "chatcmpl-local"
    created = int(time.time())
    model = DEFAULT_MODEL
    for payload in sse_lines(resp):
        if payload == "[DONE]":
            break
        try:
            obj = json.loads(payload)
        except Exception:  # noqa: BLE001
            continue
        if obj.get("id"):
            resp_id = obj["id"]
        if obj.get("created"):
            created = obj["created"]
        if obj.get("model"):
            model = obj["model"]
        if obj.get("usage"):
            usage = obj["usage"]
        for choice in obj.get("choices") or []:
            delta = choice.get("delta") or {}
            if delta.get("content"):
                full_content.append(delta["content"])
            if delta.get("reasoning_content"):
                reasoning.append(delta["reasoning_content"])
            for call in delta.get("tool_calls") or []:
                idx = call.get("index", 0)
                item = tool_calls.setdefault(idx, {
                    "id": call.get("id") or ("call_%d" % idx),
                    "type": "function",
                    "function": {"name": "", "arguments": ""},
                })
                fn = call.get("function") or {}
                if fn.get("name"):
                    item["function"]["name"] += fn["name"]
                if fn.get("arguments"):
                    item["function"]["arguments"] += fn["arguments"]
                if call.get("id"):
                    item["id"] = call["id"]
            if choice.get("finish_reason") is not None:
                finish_reason = choice["finish_reason"]
    message: Dict[str, Any] = {"role": "assistant", "content": "".join(full_content)}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if tool_calls:
        calls = [tool_calls[k] for k in sorted(tool_calls)]
        for call in calls:
            call["function"]["name"] = _map_tool_name(call["function"].get("name"), mapping or {})
        message["tool_calls"] = calls
    out: Dict[str, Any] = {
        "id": resp_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": finish_reason or ("tool_calls" if tool_calls else "stop"),
        }],
    }
    if usage:
        out["usage"] = usage
    return out


def _anthropic_blocks(result: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], str]:
    """Convert an OpenAI aggregated message into Anthropic content blocks."""
    blocks: List[Dict[str, Any]] = []
    message: Dict[str, Any] = {}
    try:
        message = result["choices"][0]["message"]
    except Exception:  # noqa: BLE001
        pass
    text = message.get("content")
    if isinstance(text, str) and text:
        blocks.append({"type": "text", "text": text})
    tool_calls = message.get("tool_calls") or []
    for idx, call in enumerate(tool_calls):
        fn = call.get("function") if isinstance(call, dict) else {}
        name = str((fn or {}).get("name") or "")
        args_text = (fn or {}).get("arguments") or "{}"
        try:
            args = json.loads(args_text) if isinstance(args_text, str) else args_text
        except Exception:  # noqa: BLE001
            args = {}
        if not isinstance(args, dict):
            args = {"value": args}
        blocks.append({
            "type": "tool_use",
            "id": str(call.get("id") or ("toolu_%d" % idx)),
            "name": name,
            "input": args,
        })
    if not blocks:
        blocks.append({"type": "text", "text": ""})
    return blocks, ("tool_use" if tool_calls else "end_turn")


def _anthropic_response(result: Dict[str, Any], model: str) -> Dict[str, Any]:
    blocks, stop_reason = _anthropic_blocks(result)
    usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
    return {
        "id": "msg_" + uuid.uuid4().hex[:24],
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": blocks,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": int(usage.get("prompt_tokens") or 0),
            "output_tokens": int(usage.get("completion_tokens") or 0),
        },
    }


def _ev(name: str, obj: Dict[str, Any]) -> str:
    return "event: %s\ndata: %s\n\n" % (name, json.dumps(obj, ensure_ascii=False))


def _anthropic_stream_events(result: Dict[str, Any], model: str) -> Iterable[str]:
    blocks, stop_reason = _anthropic_blocks(result)
    usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
    msg_id = "msg_" + uuid.uuid4().hex[:24]
    yield _ev("message_start", {
        "type": "message_start",
        "message": {
            "id": msg_id, "type": "message", "role": "assistant", "model": model,
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": int(usage.get("prompt_tokens") or 0), "output_tokens": 0},
        },
    })
    for idx, block in enumerate(blocks):
        if block["type"] == "text":
            yield _ev("content_block_start", {"type": "content_block_start", "index": idx, "content_block": {"type": "text", "text": ""}})
            if block.get("text"):
                yield _ev("content_block_delta", {"type": "content_block_delta", "index": idx, "delta": {"type": "text_delta", "text": block["text"]}})
        else:
            yield _ev("content_block_start", {"type": "content_block_start", "index": idx, "content_block": {"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}})
            yield _ev("content_block_delta", {"type": "content_block_delta", "index": idx, "delta": {"type": "input_json_delta", "partial_json": json.dumps(block.get("input") or {}, ensure_ascii=False)}})
        yield _ev("content_block_stop", {"type": "content_block_stop", "index": idx})
    yield _ev("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None}, "usage": {"output_tokens": int(usage.get("completion_tokens") or 0)}})
    yield _ev("message_stop", {"type": "message_stop"})


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))
        sys.stderr.flush()

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _send_json(self, code: int, obj: Any):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_text(self, code: int, text: str):
        data = text.encode("utf-8")
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _start_chunked(self, content_type: str):
        self.send_response(200)
        self._cors()
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

    def _write_chunk(self, raw: bytes):
        self.wfile.write(("%x\r\n" % len(raw)).encode() + raw + b"\r\n")
        self.wfile.flush()

    def _end_chunked(self):
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if path == "/healthz":
            self._send_json(200, {"ok": True, "service": "opencode-zen-free-proxy", "default_model": DEFAULT_MODEL})
            return
        if path in ("", "/", "/v1", "/v1/models", "/models"):
            self._send_json(200, {
                "object": "list",
                "data": [{"id": model, "object": "model", "created": 0, "owned_by": "opencode"} for model in FREE_MODELS],
            })
            return
        self._send_text(404, "opencode free proxy: 404 " + self.path)

    def _read_json(self) -> Dict[str, Any]:
        n = int(self.headers.get("Content-Length", "0") or "0")
        body = json.loads(self.rfile.read(n).decode("utf-8"))
        if not isinstance(body, dict):
            raise ValueError("body must be a JSON object")
        return body

    def _upstream_error(self, error: urllib.error.HTTPError) -> Dict[str, Any]:
        raw = error.read() or b""
        try:
            obj = json.loads(raw.decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            obj = {"error": {"message": raw.decode("utf-8", "replace")[:1000]}}
        msg = ""
        try:
            msg = str((obj.get("error") or {}).get("message") or "")
        except Exception:  # noqa: BLE001
            pass
        if error.code == 429 and "FreeUsageLimitError" in msg:
            obj["error"]["message"] = msg + " (OpenCode Zen free tier: request was treated as not coming from OpenCode; check headers/env/tools.)"
        return obj

    def do_POST(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if path in ("/v1/messages", "/messages"):
            self._handle_anthropic()
            return
        if path not in ("/v1/chat/completions", "/chat/completions"):
            self._send_text(404, "use /v1/chat/completions or /v1/messages")
            return
        if not is_public_auth(self.headers):
            self._send_json(401, {"error": {"message": "invalid API key: use public"}})
            return
        try:
            client_body = self._read_json()
        except Exception as error:  # noqa: BLE001
            self._send_json(400, {"error": {"message": "invalid JSON: %r" % (error,)}})
            return
        want_stream = bool(client_body.get("stream", False))
        try:
            up_body, mapping = build_upstream_body(client_body)
            session = session_id(self.headers, client_body)
            resp = open_upstream(up_body, session)
        except urllib.error.HTTPError as error:
            self._send_json(error.code, self._upstream_error(error))
            return
        except Exception as error:  # noqa: BLE001
            self._send_json(502, {"error": {"message": "upstream failed: %r" % (error,)}})
            return
        try:
            if want_stream:
                self._start_chunked("text/event-stream; charset=utf-8")
                try:
                    for raw in resp:
                        try:
                            line = raw.decode("utf-8", "replace").rstrip("\r\n")
                        except Exception:  # noqa: BLE001
                            continue
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if not payload:
                            continue
                        payload = _map_stream_payload(payload, mapping)
                        self._write_chunk(("data: " + payload + "\n\n").encode("utf-8"))
                        if payload == "[DONE]":
                            break
                    self._end_chunked()
                except Exception:  # noqa: BLE001
                    self.close_connection = True
            else:
                result = aggregate_response(resp, mapping)
                self._send_json(200, result)
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass

    def _handle_anthropic(self):
        if not is_public_auth(self.headers):
            self._send_json(401, anthropic_error(401, "invalid x-api-key: *** public", "authentication_error"))
            return
        try:
            body = self._read_json()
        except Exception as error:  # noqa: BLE001
            self._send_json(400, anthropic_error(400, "invalid JSON: %s" % error))
            return
        model = str(body.get("model") or DEFAULT_MODEL)
        want_stream = bool(body.get("stream", False))
        try:
            openai_body = anthropic_to_openai(body)
            up_body, mapping = build_upstream_body(openai_body)
            session = session_id(self.headers, openai_body)
            resp = open_upstream(up_body, session)
        except urllib.error.HTTPError as error:
            err = self._upstream_error(error)
            detail = ""
            try:
                detail = str((err.get("error") or {}).get("message") or "")
            except Exception:  # noqa: BLE001
                pass
            err_type = "rate_limit_error" if error.code == 429 else "api_error"
            self._send_json(error.code, anthropic_error(error.code, detail or "upstream error", err_type))
            return
        except Exception as error:  # noqa: BLE001
            self._send_json(502, anthropic_error(502, "upstream failed: %s" % error, "api_error"))
            return
        try:
            result = aggregate_response(resp, mapping)
            if want_stream:
                self._start_chunked("text/event-stream; charset=utf-8")
                try:
                    for event in _anthropic_stream_events(result, model):
                        self._write_chunk(event.encode("utf-8"))
                    self._end_chunked()
                except Exception:  # noqa: BLE001
                    self.close_connection = True
            else:
                self._send_json(200, _anthropic_response(result, model))
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass


def create_server(host: str, port: int) -> ThreadingHTTPServer:
    """Create the local proxy server (used by the MoviePilot plugin and CLI)."""
    return ThreadingHTTPServer((host, int(port)), Handler)


def main():
    port = DEFAULT_PORT
    if len(sys.argv) > 1:
        try:
            port = int(sys.argv[1])
        except ValueError:
            print("端口必须是数字")
            sys.exit(1)
    print("OpenCode 免费模型本地中转已启动：")
    print("  Base URL : http://127.0.0.1:%d/v1" % port)
    print("  API Key  : public")
    print("  Model    : %s" % DEFAULT_MODEL)
    print("  上游     : %s" % UPSTREAM_URL)
    print("Ctrl+C 退出。\n", flush=True)
    srv = create_server(HOST, port)
    srv.daemon_threads = True
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
        srv.server_close()


if __name__ == "__main__":
    main()
