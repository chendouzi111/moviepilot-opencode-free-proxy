"""Small Anthropic Messages API <-> OpenAI Chat Completions compatibility helpers."""
from __future__ import annotations

import json
import time
import uuid
from typing import Any, Dict, Iterable, Iterator, List, Optional

PUBLIC_API_KEY = "public"


def get_api_key(headers: Any) -> str:
    key = ""
    try:
        key = str(headers.get("x-api-key") or "").strip()
    except Exception:
        key = ""
    if not key:
        try:
            auth = str(headers.get("authorization") or "").strip()
            if auth.lower().startswith("bearer "):
                key = auth[7:].strip()
        except Exception:
            key = ""
    return key


def is_public_auth(headers: Any) -> bool:
    return get_api_key(headers) == PUBLIC_API_KEY


def anthropic_error(status: int, message: str, err_type: str = "invalid_request_error") -> Dict[str, Any]:
    return {"type": "error", "error": {"type": err_type, "message": message}}


def _text_of_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
                continue
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                parts.append(str(block.get("text") or ""))
            elif btype == "tool_result":
                parts.append(_text_of_content(block.get("content")))
            elif btype == "image":
                parts.append("[image]")
            elif btype == "tool_use":
                parts.append(f"[tool_use {block.get('name')}: {json.dumps(block.get('input') or {}, ensure_ascii=False)}]")
        return "\n".join(p for p in parts if p)
    if content is None:
        return ""
    return str(content)


def anthropic_to_openai(body: Dict[str, Any]) -> Dict[str, Any]:
    """Convert an Anthropic /v1/messages request into an OpenAI chat body.

    Preserves tool_use / tool_result blocks as OpenAI tool_calls / tool messages so the
    Doubao prompt layer can show the model a coherent tool-calling conversation.
    """
    messages: List[Dict[str, Any]] = []
    system = body.get("system")
    if system:
        sys_text = _text_of_content(system)
        if sys_text:
            messages.append({"role": "system", "content": sys_text})
    for m in body.get("messages") or []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user")
        if role not in ("user", "assistant", "system"):
            role = "user"
        content = m.get("content")
        if isinstance(content, list):
            texts: List[str] = []
            tool_uses: List[Dict[str, Any]] = []
            tool_results: List[Dict[str, Any]] = []
            for block in content:
                if isinstance(block, str):
                    texts.append(block)
                elif isinstance(block, dict):
                    btype = block.get("type")
                    if btype == "text":
                        texts.append(str(block.get("text") or ""))
                    elif btype == "tool_use":
                        tool_uses.append(block)
                    elif btype == "tool_result":
                        tool_results.append(block)
                    elif btype == "image":
                        texts.append("[image]")
            if role == "assistant":
                msg: Dict[str, Any] = {"role": "assistant", "content": "\n".join(t for t in texts if t)}
                if tool_uses:
                    msg["tool_calls"] = [
                        {
                            "id": str(block.get("id") or ("call_" + uuid.uuid4().hex[:20])),
                            "type": "function",
                            "function": {
                                "name": str(block.get("name") or ""),
                                "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                            },
                        }
                        for block in tool_uses
                    ]
                messages.append(msg)
            else:
                for block in tool_results:
                    messages.append({
                        "role": "tool",
                        "tool_call_id": str(block.get("tool_use_id") or ""),
                        "content": _text_of_content(block.get("content")),
                    })
                if texts or not tool_results:
                    messages.append({"role": role, "content": "\n".join(t for t in texts if t)})
        else:
            messages.append({"role": role, "content": _text_of_content(content)})
    out: Dict[str, Any] = {
        "model": str(body.get("model") or ""),
        "messages": messages,
        "stream": bool(body.get("stream", False)),
    }
    for key in ("max_tokens", "temperature", "top_p"):
        if key in body and body[key] is not None:
            out[key] = body[key]
    if body.get("stop_sequences"):
        out["stop"] = body["stop_sequences"]
    raw_tools = body.get("tools")
    if isinstance(raw_tools, list):
        tools: List[Dict[str, Any]] = []
        for item in raw_tools:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            tools.append({
                "type": "function",
                "function": {
                    "name": name,
                    "description": str(item.get("description") or ""),
                    "parameters": item.get("input_schema") or {"type": "object", "properties": {}},
                },
            })
        if tools:
            out["tools"] = tools
    return out


def _usage_dict(usage: Optional[Dict[str, Any]]) -> Dict[str, int]:
    if not isinstance(usage, dict):
        return {"input_tokens": 0, "output_tokens": 0}
    return {
        "input_tokens": int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0),
        "output_tokens": int(usage.get("completion_tokens") or usage.get("output_tokens") or 0),
    }


def anthropic_response(text: str, model: str, usage: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {
        "id": "msg_" + uuid.uuid4().hex[:24],
        "type": "message",
        "role": "assistant",
        "model": model or "claude",
        "content": [{"type": "text", "text": text or ""}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": _usage_dict(usage),
    }


def _ev(name: str, obj: Dict[str, Any]) -> str:
    return f"event: {name}\ndata: {json.dumps(obj, ensure_ascii=False)}\n\n"


def anthropic_stream_events(chunks: Iterable[str], model: str, usage: Optional[Dict[str, Any]] = None) -> Iterator[str]:
    msg_id = "msg_" + uuid.uuid4().hex[:24]
    model_name = model or "claude"
    yield _ev("message_start", {
        "type": "message_start",
        "message": {
            "id": msg_id, "type": "message", "role": "assistant", "model": model_name,
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0},
        },
    })
    yield _ev("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
    total = 0
    for text in chunks:
        if not text:
            continue
        total += len(text)
        yield _ev("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}})
    yield _ev("content_block_stop", {"type": "content_block_stop", "index": 0})
    usage_out = {"output_tokens": max(1, total // 4)}
    yield _ev("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": usage_out})
    yield _ev("message_stop", {"type": "message_stop"})

def anthropic_tool_use_response(tool_id: str, name: str, input_obj: Dict[str, Any], model: str, usage: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Build a non-streaming Anthropic response containing one tool_use block."""
    return {
        "id": "msg_" + uuid.uuid4().hex[:24],
        "type": "message",
        "role": "assistant",
        "model": model or "claude",
        "content": [{"type": "tool_use", "id": tool_id, "name": name, "input": input_obj or {}}],
        "stop_reason": "tool_use",
        "stop_sequence": None,
        "usage": _usage_dict(usage),
    }


def anthropic_tool_use_stream_events(tool_id: str, name: str, input_obj: Dict[str, Any], model: str, usage: Optional[Dict[str, Any]] = None) -> Iterator[str]:
    """Build Anthropic SSE events for one tool_use content block."""
    msg_id = "msg_" + uuid.uuid4().hex[:24]
    model_name = model or "claude"
    yield _ev("message_start", {
        "type": "message_start",
        "message": {
            "id": msg_id, "type": "message", "role": "assistant", "model": model_name,
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0},
        },
    })
    yield _ev("content_block_start", {
        "type": "content_block_start", "index": 0,
        "content_block": {"type": "tool_use", "id": tool_id, "name": name, "input": {}},
    })
    partial = json.dumps(input_obj or {}, ensure_ascii=False)
    yield _ev("content_block_delta", {
        "type": "content_block_delta", "index": 0,
        "delta": {"type": "input_json_delta", "partial_json": partial},
    })
    yield _ev("content_block_stop", {"type": "content_block_stop", "index": 0})
    yield _ev("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": "tool_use", "stop_sequence": None},
        "usage": {"output_tokens": max(1, len(partial) // 4)},
    })
    yield _ev("message_stop", {"type": "message_stop"})
