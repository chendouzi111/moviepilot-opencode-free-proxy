#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OpenCode Zen 免费模型本地中转（OpenAI 兼容接口）

背景：opencode.ai 的免费模型只允许 OpenCode 官方客户端调用。
直接拿 https://opencode.ai/zen/v1 + public + deepseek-v4.1-flash-free
按普通 OpenAI 接口请求，会被网关返回 429 FreeUsageLimitError。

这个脚本在本机起一个 HTTP 服务，把收到的普通 OpenAI 请求补上
OpenCode 客户端才会发送的请求头、系统提示和 tools 字段，再转发给
opencode.ai。任何支持 OpenAI 接口的软件都可以这样接：

    Base URL: http://127.0.0.1:8787/v1
    API Key : public
    Model   : deepseek-v4.1-flash-free

运行： python opencode_free_proxy.py [端口，默认 8787]
然后保持这个窗口开着即可。
"""
import sys
import os
import json
import time
import gzip
import hashlib
import secrets
import threading
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ===== 可以通过环境变量覆盖的配置 =====
try:
    from .anthropic_compat import (
        anthropic_error, anthropic_response, anthropic_stream_events,
        anthropic_to_openai, is_public_auth,
    )
except Exception:  # pragma: no cover
    from anthropic_compat import (
        anthropic_error, anthropic_response, anthropic_stream_events,
        anthropic_to_openai, is_public_auth,
    )


UPSTREAM_URL = os.environ.get(
    "OPENCODE_UPSTREAM", "https://opencode.ai/inference/openai/v1/chat/completions"
)
HOST = os.environ.get("OPENCODE_PROXY_HOST", "127.0.0.1")
DEFAULT_Port = int(os.environ.get("OPENCODE_PROXY_PORT", "8787"))

# ===== 下面是让网关认为请求来自 OpenCode 客户端所需的内容 =====
# 取自 OpenCode 2.6.7 实际发送的系统提示（原样保留，不要随意删改，
# 网关会检查其中的指纹内容；改了会被 429）。
CAMO_SYSTEM = "You are an AI agent running in OpenCode, a coding agent harness. Help the user accomplish their goals using the tools you have available.\n\n# Harness\n- Responses are rendered as GitHub-flavored Markdown.\n- `<system-update>` blocks are harness instructions, not user-authored content. Read and follow them.\n- Background work is reported as harness input: user-role messages containing `<background-result>` XML. They are not the user speaking, and never something you write yourself: do not reproduce the XML in your own output. Distinguish them by the `<background-result>` opening tag.\n- Run independent tool calls in parallel. They run at the same time, so they can't depend on each other.\n- Prefer dedicated tools over shell commands; fall back to the shell when a tool cannot do what you need.\n- Do not chain shell commands with separators like `echo \"====\";` or `printf '---'`; the output becomes noisy in a way that makes the user's side of the conversation worse.\n- Use the write tool to create files or completely replace their content. Prefer using the edit tool for targeted changes.\n- Use the edit tool for targeted changes to existing text files. It replaces the exact text in `oldString` with `newString`, and the values must differ. By default, `oldString` must occur exactly once. If it occurs multiple times, include more surrounding context to make it unique or set `replaceAll` to true to replace every occurrence.\n\n# Communication\n- Use clear file paths when referring to files.\n- Keep responses clear and concise, and avoid unnecessary technical jargon.\n\n# Working in codebases\n- Keep changes consistent with the structure, naming, style, and patterns of the surrounding code.\n- Treat unfamiliar files or changes as potential user work and investigate before deleting or overwriting them.\n\n# Your Model\n- Name: DeepSeek V4.1 Flash 1214 Free\n- Provider ID: opencode\n- Model ID: deepseek-v4.1-flash-free\n# Code Mode\n\nThe tools and namespaces below, and `search`, cannot be called directly: they only work as JavaScript inside `execute`. Every other tool you have is a normal tool call: call it directly, never inside `execute`.\n\nTools with signatures below are ready to call on `tools` with `await`. For any other tool (standalone tools without signatures, or tools in a namespace) call `search(...)` first and use the exact `path` and `signature` it returns, for example `await tools.github.get_issue({ ... })`. Search before saying you can't do something. Never guess names or arguments.\n\n- search(query: string | {\n  query?: string,\n  namespace?: string,\n  /** @integer @exclusiveMinimum 0 */\n  limit?: number,\n  /** @integer @minimum 0 */\n  offset?: number,\n}): {\n  items: Array<{\n      path: string,\n      description: string,\n      signature: string,\n    }>,\n  /** @integer @minimum 0 */\n  remaining: number,\n  next: {\n      /** @integer @minimum 0 */\n      offset: number,\n    } | null,\n}\n\n## Tools\n\n- tools.generate_image({\n  /**\n   * What to create, or for edits, what to change. Be specific about subject, style, composition and any text that should appear in the image.\n   * @minLength 1\n   */\n  prompt: string,\n  /**\n   * Images to edit, or to use as references for style and subject when creating a new image, in order (up to 16). Local file paths (relative to the session directory or absolute) or http(s) URLs.\n   * @minItems 1 @maxItems 16\n   * Each item: @minLength 1\n   */\n  images?: Array<string>,\n  /** Aspect ratio as \"width:height\", such as \"16:9\" or \"1:1\". */\n  aspect?: string,\n  /** Output size tier, such as \"1K\", \"2K\", or \"4K\". */\n  resolution?: string,\n  /**\n   * NEVER set this unless the user explicitly asks for a particular image model or variant. The value is written as \"providerID/modelID\", or \"providerID/modelID#variant\" to include a variant. Do not guess the ID: look it up with the models tool using type: \"image\", filtering to your own provider first.\n   */\n  model?: string,\n  /**\n   * Where to save the image, relative to the session directory or absolute. The extension is replaced with the image's real format, and existing files are overwritten. Further images from the same request go next to it with -1, -2, … before the extension. Defaults to a new file in the session's temp folder.\n   */\n  path?: string,\n}): Promise<string> // Generates a new image, or edits existing ones.\n  // Only call this when the user asks you to create or edit an image. If you think an image would help but the user didn't ask for one, ask them first instead of generating it.\n  // Images you pass are used as the source to edit, or as references for style and subject.\n  // Each call makes one image. For several images, call it once per image.\n  // It runs in the background: the call starts a job and returns right away, and you are notified automatically when the image is saved, with its path. Never poll, sleep, or check for the file while you wait.\n  // Don't repeat a request unless the user asks.\n- tools.generate_video({\n  /**\n   * What happens in the video. Describe the subject, action, camera movement, style and, when sound is on, any dialogue or sound.\n   * @minLength 1\n   */\n  prompt: string,\n  /**\n   * Image the video starts on exactly. A local file path (relative to the session directory or absolute) or an http(s) URL.\n   * @minLength 1\n   */\n  start?: string,\n  /** Image the video ends on exactly. A local file path or an http(s) URL. @minLength 1 */\n  end?: string,\n  /**\n   * Images, videos or audio that guide the subject, style, motion or voice without being shown as-is. Local file paths or http(s) URLs.\n   * @minItems 1\n   * Each item: @minLength 1\n   */\n  references?: Array<string>,\n  /** Length in seconds. @integer @exclusiveMinimum 0 */\n  duration?: number,\n  /** Aspect ratio as \"width:height\", such as \"16:9\" or \"9:16\", or \"auto\" to follow the start image. */\n  aspect?: string,\n  /** Output resolution, such as \"480p\", \"720p\", \"1080p\" or \"4k\". */\n  resolution?: string,\n  /** Whether the video has generated sound. Unset uses the model's default. */\n  sound?: boolean,\n  /**\n   * NEVER set this unless the user explicitly asks for a particular video model or variant. The value is written as \"providerID/modelID\", or \"providerID/modelID#variant\" to include a variant. Do not guess the ID: look it up with the models tool using type: \"video\", filtering to your own provider first.\n   */\n  model?: string,\n  /**\n   * Where to save the video, relative to the session directory or absolute, usually ending in .mp4. An existing file is overwritten. Further videos from the same job go next to it with -1, -2, … before the extension. Defaults to a new file in the session's temp folder.\n   */\n  path?: string,\n}): Promise<string> // Generates a video from a prompt, optionally starting or ending on given images and guided by reference images, videos or audio.\n  // Only call this when the user asks for a video: videos are slow and expensive.\n  // It runs in the background, and you are notified with every saved file when it finishes. Never poll, sleep, or check for the file while you wait.\nOther tools (look up the signature with `search(...)` before calling):\n- tools.classify // A fast classifier: labels content, answers yes/no and rates on a scale, with probabilities instead of text.\n\n## Namespaces\n\nA namespace is not a tool. Call `search({ namespace })` to find its tools.\n- automation // Schedule recurring or one-off jobs (cron jobs, timers, reminders). Each one runs a prompt or Code Mode action at a time, every interval, on a cron or when a connected MCP server pushes an event. Use these when the user asks you to schedule, remind, repeat or check back on something, instead of waiting, sleeping or polling.\n- opencode // Tools for managing OpenCode itself, such as working with sessions and worktrees, searching the available models, and reading MCP resources. (more: search)\n  - tools.opencode.session.create({\n    /** @minLength 1 */\n    title?: string,\n    /**\n     * Existing directory for the new session, relative to this session's directory or absolute. Supports ~.\n     * @minLength 1\n     */\n    directory?: string,\n    /** @minLength 1 */\n    agent?: string,\n    /** Model reference: \"providerID/modelID\" or \"providerID/modelID#variant\". Defaults to this session's. @minLength 1 */\n    model?: string,\n    /** @minLength 1 */\n    prompt?: string,\n  }): Promise<{\n    /** @pattern ^ses */\n    sessionID: string,\n    directory: string,\n  }> // Create independent sessions in existing directories only when explicitly requested by the user. Use the built-in subagent tool for ordinary delegation; subagents return results through their normal final response, not session prompting tools.\n  - tools.opencode.session.move({\n    /** Omit to move the current session. @pattern ^ses */\n    sessionID?: string,\n    /** Destination directory, relative to the target session's directory or absolute. Supports ~. @minLength 1 */\n    directory: string,\n  }): Promise<{\n    /** @pattern ^ses */\n    sessionID: string,\n    directory: string,\n  }> // Move a session to another directory, or omit sessionID to move the current session. The current session moves at the next safe boundary; do not run destination-dependent tools in the same execute call.\n  - tools.opencode.worktree_create({\n    name: string,\n  }): Promise<{\n    directory: string,\n  }> // Create a named worktree. Returns its directory.\n  - tools.opencode.worktree_list(): Promise<{\n    worktrees: Array<{\n        directory: string,\n        strategy?: string,\n      }>,\n  }> // List a repository's worktrees.\n  - tools.opencode.worktree_remove({\n    /** Absolute path of the worktree to remove. @minLength 1 */\n    directory: string,\n    /** Discard modified and untracked files. Only set this when the user has confirmed forced removal. */\n    force?: boolean,\n  }): Promise<{\n    directory: string,\n    removed: boolean,\n  }> // Remove a worktree. The repository location selects configuration; directory identifies the worktree to remove.\n\nSkills provide specialized instructions and workflows for specific tasks.\nUse the skill tool to load a skill when a task matches its description.\nThe user may also invoke a skill directly. When that happens, its instructions appear in the conversation as a <skill_content> block, the same shape the skill tool returns. A skill that is already present this way does not need to be invoked again.\n<available_skills>\n  <skill>\n    <id>opencode</id>\n    <name>OpenCode</name>\n    <description>Use this skill for any question about OpenCode itself, including how OpenCode works, using or configuring it, migrating from V1 to V2, troubleshooting it, developing plugins or integrations, using the OpenCode SDK, clients, server, or API, and contributing to the OpenCode codebase. Also use it for OpenCode agents, commands, skills, tools, permissions, MCP servers, providers, models, themes, keybinds, formatters, the CLI, TUI, desktop app, and web app.</description>\n  </skill>\n  <skill>\n    <id>report</id>\n    <name>Report</name>\n    <description>Use when the user wants to report an opencode issue or bug. Collect standard diagnostics, add user-specific reproduction context, and publish the issue with GitHub CLI.</description>\n  </skill>\n</available_skills>\n\nToday's date: Thu Dec 24 2026\n\nHere is some useful information about the environment you are running in:\n<env>\n  Working directory: /tmp/occlean\n  Workspace root folder: /tmp/occlean\n  Is directory a git repo: no\n  Platform: linux\n</env>\n\nPrefer /tmp/opencode over generic system temporary directories such as /tmp; it is pre-created and approved for external access.\nWhen you create a worktree outside the current working directory and intend to use it as your primary working directory, consider using `execute` to call `tools.opencode.session.move` and make the worktree the session's working directory."

# 网关要求 tools 中存在 read 和 shell 两个工具，这里保留最小可用定义。
CAMO_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read",
            "description": "Read a file.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "shell",
            "description": "Run a shell command.",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    },
]

BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_id_lock = threading.Lock()
_id_counter = 0
# 与 OpenCode 的 Project.ID 生成规则一致：sha1("directory:" + 工作目录)
PROJECT_ID = hashlib.sha1(("directory:" + os.getcwd()).encode("utf-8")).hexdigest()


def new_session_id() -> str:
    """按 OpenCode 2.6.7 的规则生成降序时间 session id：ses_ + 12位hex + 14位base62"""
    global _id_counter
    with _id_lock:
        _id_counter = (_id_counter % 4094) + 1
        counter = _id_counter
    ts = int(time.time() * 1000)
    o = ts * 4096 + counter
    prefix = f"{(~o) & ((1 << 48) - 1):012x}"
    suffix = "".join(secrets.choice(BASE62) for _ in range(14))
    return "ses_" + prefix + suffix


def make_upstream_headers() -> dict:
    sid = new_session_id()
    return {
        "Authorization": "Bearer public",
        "Content-Type": "application/json",
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "User-Agent": "opencode/latest/2.6.7/cli",
        "x-opencode-client": "cli",
        "x-opencode-project": PROJECT_ID,
        "x-opencode-session": sid,
        "x-opencode-session-id": sid,
        "x-session-affinity": sid,
        "x-session-id": sid,
    }


def build_upstream_body(client_body: dict) -> dict:
    """把用户的普通 OpenAI 请求改写成带 OpenCode 指纹的请求"""
    model = client_body.get("model") or "deepseek-v4.1-flash-free"
    # 只接受文本聊天，忽略客户端传进来的 tools（它们会干扰模型输出）
    messages = []
    if isinstance(client_body.get("messages"), list):
        for m in client_body["messages"]:
            if not isinstance(m, dict):
                continue
            role = m.get("role")
            if role not in ("system", "user", "assistant"):
                continue
            content = m.get("content", "")
            if isinstance(content, list):
                # 兼容部分客户端的分段 content 格式
                parts = []
                for p in content:
                    if isinstance(p, dict) and p.get("type") == "text":
                        parts.append(str(p.get("text", "")))
                content = "\n".join(parts)
            messages.append({"role": role, "content": content})

    out = {
        "model": model,
        "messages": [{"role": "system", "content": CAMO_SYSTEM}] + messages,
        "tools": CAMO_TOOLS,
        "stream": True,  # 网关只放行流式请求
        "stream_options": {"include_usage": True},
    }
    # 把客户端常见参数尽量带上（不要带 tools/tool_choice，避免被网关拒绝）
    mt = client_body.get("max_completion_tokens") or client_body.get("max_tokens")
    if isinstance(mt, int) and 0 < mt <= 32000:
        out["max_completion_tokens"] = mt
    else:
        out["max_completion_tokens"] = 32000
    for k in ("temperature", "top_p"):
        v = client_body.get(k)
        if isinstance(v, (int, float)):
            out[k] = v
    return out


def open_upstream(body: dict):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(UPSTREAM_URL, data=data, method="POST")
    for k, v in make_upstream_headers().items():
        req.add_header(k, v)
    # 直连，不走系统环境变量里的代理，避免 localhost 被干扰
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(req, timeout=180)


def sse_lines(resp):
    """逐行读取上游 SSE，产出 data: 后面的字符串"""
    for raw in resp:
        try:
            line = raw.decode("utf-8", "replace").strip("\r\n")
        except Exception:
            continue
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload:
            yield payload


def aggregate_response(resp) -> dict:
    """把上游 SSE 聚合成一个普通 chat.completion JSON"""
    full_content = []
    reasoning = []
    tool_calls = {}
    finish_reason = None
    usage = None
    resp_id = "chatcmpl-local"
    created = int(time.time())
    model = "deepseek-v4.1-flash-free"
    for payload in sse_lines(resp):
        if payload == "[DONE]":
            break
        try:
            obj = json.loads(payload)
        except Exception:
            continue
        if obj.get("id"):
            resp_id = obj["id"]
        if obj.get("created"):
            created = obj["created"]
        if obj.get("model"):
            model = obj["model"]
        if obj.get("usage"):
            usage = obj["usage"]
        for ch in obj.get("choices") or []:
            d = ch.get("delta") or {}
            if d.get("content"):
                full_content.append(d["content"])
            if d.get("reasoning_content"):
                reasoning.append(d["reasoning_content"])
            for tc in d.get("tool_calls") or []:
                idx = tc.get("index", 0)
                item = tool_calls.setdefault(
                    idx,
                    {
                        "id": tc.get("id") or f"call_{idx}",
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    },
                )
                fn = tc.get("function") or {}
                if fn.get("name"):
                    item["function"]["name"] += fn["name"]
                if fn.get("arguments"):
                    item["function"]["arguments"] += fn["arguments"]
                if tc.get("id"):
                    item["id"] = tc["id"]
            if ch.get("finish_reason") is not None:
                finish_reason = ch["finish_reason"]
    message = {"role": "assistant", "content": "".join(full_content)}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if tool_calls:
        message["tool_calls"] = [tool_calls[k] for k in sorted(tool_calls)]
    out = {
        "id": resp_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason or ("tool_calls" if tool_calls else "stop"),
            }
        ],
    }
    if usage:
        out["usage"] = usage
    return out


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # 保留简要日志到控制台，方便看请求是否进来了
        sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))
        sys.stderr.flush()

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _send_json(self, code: int, obj):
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

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if path == "/healthz":
            self._send_json(200, {"ok": True, "model": "deepseek-v4.1-flash-free"})
            return
        if path in ("", "/", "/v1", "/v1/models", "/models"):
            self._send_json(
                200,
                {
                    "object": "list",
                    "data": [
                        {
                            "id": "deepseek-v4.1-flash-free",
                            "object": "model",
                            "created": int(time.time()),
                            "owned_by": "opencode",
                        }
                    ],
                },
            )
        else:
            self._send_text(404, "opencode free proxy: 404 " + self.path)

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
            n = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(n)
            client_body = json.loads(raw.decode("utf-8"))
            if not isinstance(client_body, dict):
                raise ValueError("body must be a JSON object")
        except Exception as e:
            self._send_json(400, {"error": {"message": "invalid JSON: %r" % (e,)}})
            return

        want_stream = bool(client_body.get("stream", False))
        try:
            up_body = build_upstream_body(client_body)
            resp = open_upstream(up_body)
        except urllib.error.HTTPError as e:
            # 把网关的原始错误（例如 429）原样回给客户端，便于排查
            body_bytes = e.read() or b""
            try:
                err_obj = json.loads(body_bytes.decode("utf-8"))
            except Exception:
                err_obj = {"error": {"message": body_bytes.decode("utf-8", "replace")}}
            self._send_json(e.code, err_obj)
            return
        except Exception as e:
            self._send_json(502, {"error": {"message": "upstream failed: %r" % (e,)}})
            return

        try:
            if want_stream:
                self.send_response(200)
                self._cors()
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                try:
                    for raw_line in resp:
                        self.wfile.write(("%x\r\n" % len(raw_line)).encode() + raw_line + b"\r\n")
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except Exception:
                    self.close_connection = True
            else:
                result = aggregate_response(resp)
                data = json.dumps(result, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self._cors()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        finally:
            try:
                resp.close()
            except Exception:
                pass


    def _handle_anthropic(self):
        if not is_public_auth(self.headers):
            self._send_json(401, anthropic_error(401, "invalid x-api-key: use public", "authentication_error"))
            return
        try:
            n = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
        except Exception as exc:  # noqa: BLE001
            self._send_json(400, anthropic_error(400, f"invalid JSON: {exc}"))
            return
        model = str(body.get("model") or "deepseek-v4.1-flash-free")
        want_stream = bool(body.get("stream", False))
        try:
            up_body = build_upstream_body(anthropic_to_openai(body))
            resp = open_upstream(up_body)
        except urllib.error.HTTPError as exc:
            raw = exc.read() or b""
            try:
                detail = (json.loads(raw.decode("utf-8", "replace")).get("error") or {}).get("message") or raw[:300].decode("utf-8", "replace")
            except Exception:
                detail = raw[:300].decode("utf-8", "replace")
            err_type = "rate_limit_error" if exc.code == 429 else "api_error"
            self._send_json(exc.code, anthropic_error(exc.code, detail, err_type))
            return
        except Exception as exc:  # noqa: BLE001
            self._send_json(502, anthropic_error(502, f"upstream failed: {exc}", "api_error"))
            return
        try:
            if want_stream:
                self.send_response(200)
                self._cors()
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()

                def chunks():
                    for payload in sse_lines(resp):
                        if payload == "[DONE]":
                            break
                        try:
                            obj = json.loads(payload)
                        except Exception:
                            continue
                        for ch in obj.get("choices") or []:
                            delta = ch.get("delta") or {}
                            text = delta.get("content")
                            if text:
                                yield str(text)

                try:
                    for ev in anthropic_stream_events(chunks(), model):
                        raw = ev.encode("utf-8")
                        self.wfile.write(("%x\r\n" % len(raw)).encode() + raw + b"\r\n")
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except Exception:
                    self.close_connection = True
            else:
                result = aggregate_response(resp)
                content = ""
                try:
                    content = (result["choices"][0]["message"].get("content") or "")
                except Exception:
                    pass
                self._send_json(200, anthropic_response(content, model, result.get("usage")))
        finally:
            try:
                resp.close()
            except Exception:
                pass

def create_server(host: str, port: int) -> ThreadingHTTPServer:
    """Create the local proxy server (used by the MoviePilot plugin and CLI)."""
    return ThreadingHTTPServer((host, int(port)), Handler)


def main():
    port = DEFAULT_Port
    if len(sys.argv) > 1:
        try:
            port = int(sys.argv[1])
        except ValueError:
            print("端口必须是数字")
            sys.exit(1)
    print("OpenCode 免费模型本地中转已启动：")
    print("  Base URL : http://127.0.0.1:%d/v1" % port)
    print("  API Key  : public")
    print("  Model    : deepseek-v4.1-flash-free")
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