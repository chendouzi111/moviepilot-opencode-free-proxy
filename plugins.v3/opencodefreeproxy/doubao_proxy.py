"""Doubao web free-model proxy + Ark fallback for OpenCodeFreeProxy.

- QR login flow adapted from doubaowebapi (Apache-2.0) — stdlib only.
- Chat protocol adapted from DoubaoWork2API (personal-use reverse engineering):
  POST https://www.doubao.com/chat/completion with login cookies + device params.
- Optional Volcengine Ark fallback (OpenAI-compatible official API).
"""
from __future__ import annotations

import base64
import json
import random
import re
import secrets
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Iterator, List, Optional, Tuple

import httpx

try:
    from .anthropic_compat import (
        anthropic_error, anthropic_response, anthropic_stream_events,
        anthropic_to_openai, is_public_auth,
        anthropic_tool_use_response, anthropic_tool_use_stream_events,
    )
except Exception:  # pragma: no cover
    from anthropic_compat import (
        anthropic_error, anthropic_response, anthropic_stream_events,
        anthropic_to_openai, is_public_auth,
        anthropic_tool_use_response, anthropic_tool_use_stream_events,
    )

try:
    from . import doubao_qr_login as qr_mod
except Exception:  # pragma: no cover
    import doubao_qr_login as qr_mod

DOUBAO_API_URL = "https://www.doubao.com/chat/completion"
DEFAULT_MODEL_KEY = "3"
DEFAULT_BOT_ID = "7338286299411103781"
DEFAULT_CHROMIUM = "147.0.7727.149"
LOCATION_PERMISSIONS = ("ACCESS_COARSE_LOCATION", "ACCESS_FINE_LOCATION", "ACCESS_BACKGROUND_LOCATION")

MODEL_ALIASES = {
    "ds-4.1-1214": DEFAULT_MODEL_KEY,
    "deepseek-v4.1-flash-1214": DEFAULT_MODEL_KEY,
    "deepseek-v4-1-flash-1214": DEFAULT_MODEL_KEY,
    "deepseek-v4-1-flash-261214": DEFAULT_MODEL_KEY,
    "doubao-free": DEFAULT_MODEL_KEY,
    "doubao": DEFAULT_MODEL_KEY,
    "快速": "0",
    "专家": "3",
}


class DoubaoError(RuntimeError):
    """Doubao upstream error with optional HTTP status."""

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


def resolve_model(model: str, selected_key: str = DEFAULT_MODEL_KEY) -> Tuple[str, str]:
    """Map a requested/selected model to normal-chat mode (0=快速, 3=专家).

    Work-mode models (person-*, seed-*, 5, 9) trigger Doubao's cloud-computer work mode,
    so they are never sent; they fall back to the selected normal-chat mode instead.
    """
    name = str(model or "ds-4.1-1214").strip()
    key = str(selected_key or DEFAULT_MODEL_KEY).strip()
    if key not in ("0", "3"):
        key = DEFAULT_MODEL_KEY
    if name in MODEL_ALIASES or name in ("", "ds-4.1-1214", "doubao-free", "doubao"):
        return name or "ds-4.1-1214", MODEL_ALIASES.get(name, key)
    if name in ("0", "3"):
        return name, name
    return name, key


def _parse_rate(tag_list: Any) -> Dict[str, Any]:
    tags = []
    if isinstance(tag_list, list):
        for t in tag_list:
            if isinstance(t, dict) and t.get("text"):
                tags.append(str(t["text"]))
    text = "；".join(tags)
    mult = None
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*[xX]", text)
    if m:
        try:
            mult = float(m.group(1))
        except ValueError:
            mult = None
    free = ("免费" in text) or (mult is not None and mult <= 0)
    if free:
        rate_display = "免费"
    elif mult is not None:
        rate_display = f"{mult:g}x"
    elif text:
        rate_display = text
    else:
        rate_display = "费率未标注"
    return {"tag": text, "rate_multiplier": mult, "free": free, "rate_display": rate_display, "tags": tags}


def fetch_model_list(session: Dict[str, Any], timeout: float = 20.0) -> List[Dict[str, Any]]:
    """Read the logged-in Doubao web model list from the server-rendered chat page."""
    cookies = session.get("cookies") or {}
    if not cookies.get("sessionid"):
        raise DoubaoError("豆包未登录", 401)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items()),
    }
    with httpx.Client(timeout=httpx.Timeout(timeout, connect=10.0), follow_redirects=True, trust_env=False) as client:
        resp = client.get("https://www.doubao.com/chat/", headers=headers)
        if resp.status_code != 200:
            raise DoubaoError(f"读取豆包模型列表失败：HTTP {resp.status_code}", resp.status_code)
        html = resp.text
    m = re.search(r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*;?\s*</script>", html, re.S)
    if not m:
        raise DoubaoError("读取豆包模型列表失败：页面数据缺失", 502)
    try:
        data = json.loads(m.group(1))
    except Exception as exc:  # noqa: BLE001
        raise DoubaoError(f"读取豆包模型列表失败：解析数据失败 {exc}", 502)
    entries: List[Dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            ml = node.get("model_list")
            if isinstance(ml, dict) and isinstance(ml.get("item_list"), list):
                for it in ml["item_list"]:
                    if isinstance(it, dict) and it.get("model_item_key") and it.get("name"):
                        entries.append(it)
            menu = node.get("menu_conf")
            if isinstance(menu, dict) and isinstance(menu.get("item_list"), list):
                for it in menu["item_list"]:
                    if isinstance(it, dict) and it.get("model_item_key") and it.get("name"):
                        entries.append(it)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)
    seen = set()
    models: List[Dict[str, Any]] = []
    for it in entries:
        key = str(it.get("model_item_key") or "").strip()
        name = str(it.get("name") or "").strip()
        if not key or not name or key in seen:
            continue
        # Only normal chat modes (快速/专家) are safe here; person-* / seed-* / 5 / 9 use Doubao work mode (cloud computer).
        if key not in ("0", "3"):
            continue
        seen.add(key)
        rate = {"rate_display": "免费", "rate_multiplier": 0.0, "free": True, "tag": "普通对话"}
        extra = it.get("model_extra_params") if isinstance(it.get("model_extra_params"), dict) else {}
        effort = it.get("reasoning_effort_config") if isinstance(it.get("reasoning_effort_config"), dict) else {}
        default_level = effort.get("default_level") if effort else (0 if key == "0" else 3)
        label = f"{name}（普通对话） · 免费"
        models.append({
            "id": key,
            "model_item_key": key,
            "name": name,
            "rate_display": rate["rate_display"],
            "rate_multiplier": rate["rate_multiplier"],
            "free": rate["free"],
            "rate_tag": rate["tag"],
            "model_extra_params": extra,
            "default_reasoning_level": default_level,
            "label": label,
        })
    return models


def messages_to_text(messages: List[Dict[str, Any]]) -> str:
    """Flatten OpenAI/Anthropic-converted messages into a Doubao prompt, preserving tool turns."""
    parts: List[str] = []
    tool_names: Dict[str, str] = {}
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user")
        content = m.get("content", "")
        if isinstance(content, list):
            texts = []
            for p in content:
                if isinstance(p, dict) and p.get("type") in ("text", "input_text"):
                    texts.append(str(p.get("text", "")))
            content = "\n".join(texts)
        content = str(content or "").strip()
        if role == "assistant":
            if content:
                parts.append("助手：" + content)
            for tc in m.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                name = str(fn.get("name") or "")
                args = fn.get("arguments")
                if not isinstance(args, str):
                    args = json.dumps(args or {}, ensure_ascii=False)
                call_id = str(tc.get("id") or "")
                if call_id:
                    tool_names[call_id] = name
                parts.append(f"助手调用工具 {name}（id={call_id}）：{args}")
        elif role == "tool":
            call_id = str(m.get("tool_call_id") or "")
            name = str(m.get("name") or tool_names.get(call_id, ""))
            parts.append(f"工具结果（{name}，id={call_id}）：{content}")
        elif role == "system":
            if content:
                parts.append("系统指令：" + content)
        else:
            if content:
                parts.append(content)
    return "\n\n".join(parts).strip()


def normalize_tools(tools: Any) -> List[Dict[str, Any]]:
    """Normalize OpenAI/Anthropic tool definitions into {name, description, parameters}."""
    out: List[Dict[str, Any]] = []
    if not isinstance(tools, list):
        return out
    for item in tools:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else item
        name = str(fn.get("name") or item.get("name") or "").strip()
        if not name:
            continue
        params = fn.get("parameters") or fn.get("input_schema") or item.get("input_schema") or {"type": "object", "properties": {}}
        out.append({
            "name": name,
            "description": str(fn.get("description") or item.get("description") or ""),
            "parameters": params if isinstance(params, dict) else {"type": "object", "properties": {}},
        })
    return out


def tools_prompt(tools: List[Dict[str, Any]]) -> str:
    """Build the prompt section that asks Doubao to answer in a strict tool-call format."""
    if not tools:
        return ""
    lines = [
        "你是 MoviePilot 的函数路由器。你当前运行在函数调用接口中，下面的函数真实存在，由上游解析并执行；请按需调用，不要输出解释或改用联网搜索。",
        "可用函数（参数遵循 JSON Schema）：",
    ]
    for tool in tools:
        desc = tool["description"].replace("\n", " ")[:600]
        schema_text = json.dumps(tool["parameters"], ensure_ascii=False)
        if len(schema_text) > 2500:
            schema_text = schema_text[:2500] + "..."
        lines.append(f"- {tool['name']}：{desc}；参数 Schema：{schema_text}")
    lines.extend([
        "需要调用函数时，只输出一行严格 JSON，不要 Markdown 代码块、不要解释、不要输出其它任何文字：",
        '{"tool_call":{"name":"函数名","arguments":{...}}}',
        "每次只调用一个函数。不需要调用时正常回答用户；不要在正常回答中输出 tool_call 字样。",
        "对话中已有「工具结果」时，基于结果继续回答或按需调用下一个函数；不要编造工具结果。",
    ])
    return "\n".join(lines)


def parse_tool_call(text: str, tool_names: Optional[List[str]] = None) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Extract a strict prompt-emulated tool call from the model text."""
    raw = str(text or "").strip()
    if not raw:
        return None
    raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.I)
    raw = re.sub(r"\s*```$", "", raw)
    allowed = set(tool_names or [])
    decoder = json.JSONDecoder()
    candidates: List[Any] = []
    try:
        candidates.append(json.loads(raw))
    except Exception:  # noqa: BLE001
        pass
    for idx, ch in enumerate(raw):
        if ch != "{":
            continue
        try:
            obj, _end = decoder.raw_decode(raw[idx:])
        except Exception:  # noqa: BLE001
            continue
        if isinstance(obj, dict):
            candidates.append(obj)
    for obj in candidates:
        if not isinstance(obj, dict):
            continue
        tc = obj.get("tool_call") if isinstance(obj.get("tool_call"), dict) else obj
        name = str(tc.get("name") or tc.get("tool") or "").strip()
        if not name or (allowed and name not in allowed):
            continue
        args = tc.get("arguments") if "arguments" in tc else tc.get("args", tc.get("input", {}))
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:  # noqa: BLE001
                args = {}
        if not isinstance(args, dict):
            args = {"value": args}
        return name, args
    return None


def _uuid1() -> str:
    return str(uuid.uuid1())


def _query_params(session: Dict[str, Any], model_key: str) -> Dict[str, str]:
    dev = session.get("device_params") or {}
    params = {
        "aid": "497858",
        "real_aid": "497858",
        "device_id": str(dev.get("device_id") or "000000000000000"),
        "device_platform": "web",
        "doubao_device_platform": "web",
        "doubao_pc_version": "3.51.3",
        "pc_version": "3.51.3",
        "fp": str(dev.get("fp") or ""),
        "language": "zh",
        "os": "windows",
        "pkg_type": "release_version",
        "region": "CN",
        "samantha_web": "1",
        "sys_region": "CN",
        "tea_uuid": str(dev.get("web_id") or dev.get("device_id") or "000000000000000"),
        "use-olympus-account": "1",
        "version_code": "20800",
        "web_id": str(dev.get("web_id") or "0000000000000000000"),
        "web_platform": "browser",
        "web_tab_id": str(uuid.uuid4()),
        "tz_name": "Asia/Shanghai",
    }
    return dict(sorted(params.items()))


def _headers(session: Dict[str, Any]) -> Dict[str, str]:
    cookies = session.get("cookies") or {}
    cookie_text = "; ".join(f"{k}={v}" for k, v in cookies.items())
    csrf = str(cookies.get("passport_csrf_token") or "").strip()
    headers = {
        "x-flow-trace": f"04-{secrets.randbits(53):016x}{secrets.randbits(53):016x}-{secrets.randbits(48):016x}-01",
        "sec-ch-ua-platform": '"Linux"',
        "referer": "https://www.doubao.com/chat/",
        "sec-ch-ua": '"Chromium";v="146", "Not-A.Brand";v="24", "Google Chrome";v="146"',
        "sec-ch-ua-mobile": "?0",
        "agw-js-conv": "str, str",
        "last-event-id": "undefined",
        "user-agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36",
        "content-type": "application/json",
        "accept": "*/*",
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
        "accept-encoding": "gzip, deflate",
        "accept-language": "zh-CN,zh;q=0.9",
        "cookie": cookie_text,
    }
    if csrf:
        headers["x-tt-passport-csrf-token"] = csrf
    return headers

def build_body(text: str, model_key: str, reasoning_level: int = 5, conversation_id: str = "", extra_params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    now_ms = int(time.time() * 1000)
    key = str(model_key or "3")
    need_deep_think = 0 if key == "0" else 3
    return {
        "client_meta": {
            "local_conversation_id": f"local_{random.randrange(10 ** 15, 3 * 10 ** 15)}",
            "conversation_id": conversation_id or "",
            "bot_id": DEFAULT_BOT_ID,
            "last_section_id": "",
            "last_message_index": None,
            "local_permissions": [{"permission_name": n, "status": 3} for n in LOCATION_PERMISSIONS],
        },
        "messages": [{
            "local_message_id": _uuid1(),
            "content_block": [{
                "block_type": 10000,
                "content": {
                    "text_block": {"text": text, "icon_url": "", "icon_url_dark": "", "summary": ""},
                    "pc_event_block": "",
                },
                "block_id": str(uuid.uuid4()),
                "parent_id": "",
                "meta_info": [],
                "extra_info": {},
                "append_fields": [],
            }],
            "message_status": 0,
        }],
        "option": {
            "send_message_scene": "",
            "create_time_ms": now_ms,
            "collect_id": "",
            "is_audio": False,
            "answer_with_suggest": False,
            "agent_mode": 2,
            "tts_switch": False,
            "need_deep_think": need_deep_think,
            "click_clear_context": False,
            "from_suggest": False,
            "is_regen": False,
            "is_replace": False,
            "is_from_click_option": False,
            "is_from_click_softlink": False,
            "disable_sse_cache": False,
            "select_text_action": "",
            "is_select_text": False,
            "resend_for_regen": False,
            "scene_type": 0,
            "unique_key": _uuid1(),
            "start_seq": 0,
            "need_create_conversation": not bool(conversation_id),
            "conversation_init_option": {"need_ack_conversation": True},
            "conversation_init_ext": {
                "model_item_key": key,
                "reasoning_effort": "3",
                "mode_id": "1",
            },
            "regen_query_id": [],
            "edit_query_id": [],
            "regen_instruction": "",
            "no_replace_for_regen": False,
            "message_from": 0,
            "shared_app_name": "",
            "shared_app_id": "",
            "sse_recv_event_options": {"support_chunk_delta": True},
            "support_lazy_fetch_stream": True,
            "is_ai_playground": False,
            "is_old_user": False,
            "general_task_param": {"server_do_compare": True},
            "queue_client_state": {"queue_enabled": True, "queue_is_empty": True, "queue_submit_mode": 2},
            "recovery_option": {"is_recovery": False, "req_create_time_sec": now_ms // 1000, "append_sse_event_scene": 0},
            "message_storage_type": 0,
            "related_deleted_message_ids": {},
            "connector_info_list": [],
            "model_config": {
                "model_item_key": key,
                "model_extra_params": dict(extra_params or {}),
                "reasoning_effort": 3,
            },
            "aggregate_params": {
                "mention_skill_list": "[]",
                "mention_plugin_list": "[]",
                "mention_ext": "[{}]",
                "conversation_mode": "1",
                "mode_id": "1",
                "model_item_key": key,
                "agent_mode": "2",
                "reasoning_effort": "3",
                "provider_id": "",
            },
            "conversation_mode": 1,
        },
        "user_context": [],
        "ext": {
            "agent_mode": "2",
            "use_deep_think": "0",
            "sub_conv_firstmet_type": "1",
            "general_task_param": "{\"server_do_compare\":true}",
            "collection_id": "",
            "is_finish": "1",
            "conversation_init_option": "{\"need_ack_conversation\":true}",
            "commerce_credit_config_enable": "0",
        },
    }


def session_fp(extra_params: Optional[Dict[str, Any]]) -> str:
    """Return the fp value if present in model extra params (otherwise empty)."""
    if isinstance(extra_params, dict):
        fp = extra_params.get("fp")
        if fp:
            return str(fp)
    return ""


def doubao_stream(session: Dict[str, Any], text: str, model_key: str, reasoning_level: int = 5, extra_params: Optional[Dict[str, Any]] = None) -> Iterator[Dict[str, Any]]:
    """Yield {'type':'delta'|'reasoning'|'error'|'done', ...} from Doubao web."""
    cookies = session.get("cookies") or {}
    if not cookies.get("sessionid"):
        raise DoubaoError("豆包未登录，请先扫码登录", 401)
    body = build_body(text, model_key, reasoning_level, extra_params=extra_params)
    payload_text = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    payload = payload_text.encode("utf-8")
    query = urllib.parse.urlencode(_query_params(session, model_key))
    headers = _headers(session)
    try:
        try:
            from .abogus import ABogus
        except Exception:  # pragma: no cover
            from abogus import ABogus
        signature = ABogus(headers.get("user-agent") or "").get_value(query, body=payload_text)
        query = query + "&a_bogus=" + urllib.parse.quote(signature, safe="")
    except Exception:  # noqa: BLE001
        pass
    url = f"{DOUBAO_API_URL}?{query}"
    headers["content-length"] = str(len(payload))
    timeout = httpx.Timeout(300.0, connect=30.0)
    with httpx.Client(timeout=timeout, follow_redirects=True, trust_env=False) as client:
        with client.stream("POST", url, headers=headers, content=payload) as resp:
            if resp.status_code != 200:
                raw = resp.read().decode("utf-8", "replace")[:500]
                raise DoubaoError(f"豆包上游 HTTP {resp.status_code}: {raw}", resp.status_code)
            event_name = ""
            for line in resp.iter_lines():
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                    continue
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if not data_str or data_str == "{}":
                    continue
                try:
                    data = json.loads(data_str)
                except Exception:
                    continue
                if event_name == "STREAM_ERROR":
                    code = data.get("error_code")
                    msg = data.get("error_msg")
                    limited = code == 710022004 or "rate limit" in str(msg).lower()
                    raise DoubaoError(f"豆包上游错误 {code}: {msg}", 429 if limited else None)
                if event_name == "CHUNK_DELTA" and data.get("text"):
                    yield {"type": "delta", "text": data["text"]}
                    continue
                for op in data.get("patch_op") or []:
                    for blk in (op.get("patch_value") or {}).get("content_block") or []:
                        content = blk.get("content") or {}
                        tb = content.get("text_block") or {}
                        txt = tb.get("text")
                        if not txt:
                            continue
                        if blk.get("block_type") == 10000:
                            yield {"type": "delta", "text": txt}
                        else:
                            yield {"type": "reasoning", "text": txt}
                if event_name == "SSE_REPLY_END" and data.get("end_type") == 3:
                    break
                if data.get("error"):
                    raise DoubaoError(str(data["error"])[:500])
    yield {"type": "done"}


class DoubaoQRManager:
    """Runs the stdlib QR login flow and stores the latest state."""

    def __init__(self, on_done):
        self._qr = None
        self._lock = threading.Lock()
        self.state = "idle"
        self.message = ""
        self.qr_bytes = b""
        self.error = ""
        self.on_done = on_done

    def start(self) -> Dict[str, Any]:
        with self._lock:
            if self._qr is not None and self._qr.is_running:
                return self.snapshot()
            self.state = "fetching_qr"; self.message = "正在获取二维码..."; self.qr_bytes = b""; self.error = ""
            self._qr = qr_mod.QRLogin()

            def on_status(st, msg):
                self.state = st.value
                self.message = msg

            def done(result):
                self.state = result.status.value
                self.message = result.error or ("登录成功" if result.status.value == "confirmed" else result.status.value)
                self.error = result.error or ""
                if result.status.value == "confirmed" and result.cookies:
                    try:
                        self.on_done(result.cookies, result.device_params)
                    except Exception as exc:  # noqa: BLE001
                        self.error = str(exc)

            self._qr.start(on_status=on_status, on_done=done)
            # Wait briefly for QR image so the API can return it immediately.
            for _ in range(80):
                if self._qr.qrcode_data:
                    self.qr_bytes = self._qr.qrcode_data
                    break
                if not self._qr.is_running:
                    break
                time.sleep(0.1)
            return self.snapshot()

    def snapshot(self) -> Dict[str, Any]:
        qr_b64 = base64.b64encode(self.qr_bytes).decode("ascii") if self.qr_bytes else ""
        raw = getattr(self._qr, "last_response", None) if self._qr is not None else None
        return {
            "state": self.state,
            "message": self.message,
            "error": self.error,
            "running": bool(self._qr and self._qr.is_running),
            "qr_image": ("data:image/png;base64," + qr_b64) if qr_b64 else "",
            "last_response": raw,
        }

    def cancel(self) -> None:
        if self._qr is not None:
            self._qr.cancel()
        self.state = "cancelled"; self.message = "已取消"


class DoubaoProxyServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, plugin):
        self.plugin = plugin
        super().__init__(addr, DoubaoHandler)


class DoubaoHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _json(self, code: int, obj: Any) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if path == "/healthz":
            self._json(200, {"ok": True, "service": "doubao-free-proxy", "model": "ds-4.1-1214"})
            return
        if path in ("/v1/models", "/models"):
            key = plugin._get_doubao_model_key()
            meta = plugin._get_doubao_model_meta()
            data = [
                {"id": key, "object": "model", "owned_by": "doubao-web", "name": meta.get("name") or key, "rate": meta.get("rate_display") or "未知", "free": bool(meta.get("free"))},
                {"id": "ds-4.1-1214", "object": "model", "owned_by": "doubao-web", "name": meta.get("name") or key, "rate": meta.get("rate_display") or "未知", "free": bool(meta.get("free"))},
            ]
            self._json(200, {"object": "list", "data": data})
            return
        self._json(404, {"error": {"message": "not found"}})

    def do_POST(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if path in ("/v1/messages", "/messages"):
            self._handle_anthropic()
            return
        if path != "/v1/chat/completions":
            self._json(404, {"error": {"message": "use /v1/chat/completions or /v1/messages"}})
            return
        if not is_public_auth(self.headers):
            self._json(401, {"error": {"message": "invalid API key: use public"}})
            return
        try:
            n = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("body must be JSON object")
        except Exception as exc:  # noqa: BLE001
            self._json(400, {"error": {"message": f"invalid JSON: {exc}"}})
            return
        plugin = self.server.plugin
        model = str(body.get("model") or "ds-4.1-1214")
        messages = body.get("messages") or []
        stream = bool(body.get("stream", False))
        self._handle_doubao(plugin, messages, model, stream, body.get("tools"))

    def _begin_sse(self):
        """Send SSE response headers (chunked)."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

    def _write_chunk(self, raw: bytes):
        """Write one HTTP chunked chunk."""
        self.wfile.write(("%x\r\n" % len(raw)).encode() + raw + b"\r\n")
        self.wfile.flush()

    def _sse_data(self, obj: Any):
        """Write one OpenAI style data SSE event."""
        self._write_chunk(("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8"))

    def _end_sse(self):
        """Finish an OpenAI style SSE stream."""
        self._write_chunk(b"data: [DONE]\n\n")
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _openai_tool_response(self, call_id: str, name: str, args: Dict[str, Any], model: str) -> Dict[str, Any]:
        """Build a non-streaming OpenAI chat completion containing one tool call."""
        return {
            "id": "chatcmpl-doubao",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [{
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": call_id,
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                    }],
                },
                "finish_reason": "tool_calls",
            }],
        }

    def _write_openai_tool_stream(self, call_id: str, name: str, args: Dict[str, Any], model: str):
        """Write an OpenAI streaming tool call."""
        self._begin_sse()
        base = {"id": "chatcmpl-doubao", "object": "chat.completion.chunk", "created": int(time.time()), "model": model}
        c1 = dict(base, choices=[{"index": 0, "delta": {"role": "assistant", "content": None, "tool_calls": [{
            "index": 0, "id": call_id, "type": "function", "function": {"name": name, "arguments": ""},
        }]}, "finish_reason": None}])
        self._sse_data(c1)
        c2 = dict(base, choices=[{"index": 0, "delta": {"tool_calls": [{
            "index": 0, "function": {"arguments": json.dumps(args, ensure_ascii=False)},
        }]}, "finish_reason": None}])
        self._sse_data(c2)
        c3 = dict(base, choices=[{"index": 0, "delta": {}, "finish_reason": "tool_calls"}])
        self._sse_data(c3)
        self._end_sse()

    def _handle_anthropic(self):
        if not is_public_auth(self.headers):
            self._json(401, anthropic_error(401, "invalid x-api-key: *** public", "authentication_error"))
            return
        try:
            n = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("body must be JSON object")
        except Exception as exc:  # noqa: BLE001
            self._json(400, anthropic_error(400, f"invalid JSON: {exc}"))
            return
        plugin = self.server.plugin
        original_model = str(body.get("model") or "ds-4.1-1214")
        openai_body = anthropic_to_openai(body)
        _, model_key = resolve_model(original_model, plugin._get_doubao_model_key())
        meta = plugin._get_doubao_model_meta()
        extra = meta.get("model_extra_params") if isinstance(meta, dict) else None
        tool_list = normalize_tools(openai_body.get("tools") or [])
        text = messages_to_text(openai_body.get("messages") or [])
        if tool_list:
            text = (tools_prompt(tool_list) + "\n\n" + text).strip()
        stream = bool(body.get("stream", False))
        session = plugin._doubao_session()
        if not text:
            self._json(400, anthropic_error(400, "messages is empty"))
            return
        try:
            if not (session.get("cookies") or {}).get("sessionid"):
                raise DoubaoError("豆包未登录，请先在插件里扫码登录", 401)
            if tool_list:
                parts: List[str] = []
                for ev in doubao_stream(session, text, model_key, extra_params=extra):
                    if ev.get("type") == "delta":
                        parts.append(ev.get("text") or "")
                    elif ev.get("type") == "error":
                        raise DoubaoError(ev.get("message") or "豆包错误", 502)
                content = "".join(parts)
                call = parse_tool_call(content, [t["name"] for t in tool_list])
                if call:
                    name, args = call
                    tool_id = "toolu_" + uuid.uuid4().hex[:20]
                    if stream:
                        self._begin_sse()
                        for event in anthropic_tool_use_stream_events(tool_id, name, args, original_model):
                            self._write_chunk(event.encode("utf-8"))
                        self.wfile.write(b"0\r\n\r\n"); self.wfile.flush()
                    else:
                        self._json(200, anthropic_tool_use_response(tool_id, name, args, original_model))
                    return
                if stream:
                    self._begin_sse()
                    for event in anthropic_stream_events([content], original_model):
                        self._write_chunk(event.encode("utf-8"))
                    self.wfile.write(b"0\r\n\r\n"); self.wfile.flush()
                else:
                    self._json(200, anthropic_response(content, original_model))
                return
            gen = doubao_stream(session, text, model_key, extra_params=extra)
            if stream:
                first = next(gen, None)
                if first is None or first.get("type") == "error":
                    raise DoubaoError((first or {}).get("message") or "豆包无响应", 502)

                def chunks():
                    if first.get("type") == "delta" and first.get("text"):
                        yield str(first["text"])
                    for ev in gen:
                        if ev.get("type") == "delta" and ev.get("text"):
                            yield str(ev["text"])
                        elif ev.get("type") == "error":
                            raise DoubaoError(ev.get("message") or "豆包错误", 502)

                self._begin_sse()
                try:
                    for event in anthropic_stream_events(chunks(), original_model):
                        self._write_chunk(event.encode("utf-8"))
                    self.wfile.write(b"0\r\n\r\n"); self.wfile.flush()
                except Exception:
                    self.close_connection = True
            else:
                parts = []
                for ev in gen:
                    if ev.get("type") == "delta":
                        parts.append(ev.get("text") or "")
                    elif ev.get("type") == "error":
                        raise DoubaoError(ev.get("message") or "豆包错误", 502)
                self._json(200, anthropic_response("".join(parts), original_model))
        except Exception as exc:  # noqa: BLE001
            status = getattr(exc, "status", None) or 502
            err_type = "rate_limit_error" if status == 429 else ("authentication_error" if status == 401 else "api_error")
            self._json(status, anthropic_error(status, str(exc), err_type))

    def _handle_doubao(self, plugin, messages, model, stream, tools=None):
        session = plugin._doubao_session()
        _, model_key = resolve_model(model, plugin._get_doubao_model_key())
        meta = plugin._get_doubao_model_meta()
        extra = meta.get("model_extra_params") if isinstance(meta, dict) else None
        tool_list = normalize_tools(tools)
        text = messages_to_text(messages)
        if tool_list:
            text = (tools_prompt(tool_list) + "\n\n" + text).strip()
        if not text:
            self._json(400, {"error": {"message": "messages is empty"}})
            return
        try:
            if not session.get("cookies", {}).get("sessionid"):
                raise DoubaoError("豆包未登录，请先在插件里扫码登录", 401)
            if tool_list:
                parts: List[str] = []
                for ev in doubao_stream(session, text, model_key, extra_params=extra):
                    if ev.get("type") == "delta":
                        parts.append(ev.get("text") or "")
                    elif ev.get("type") == "error":
                        raise DoubaoError(ev.get("message") or "豆包错误", 502)
                content = "".join(parts)
                call = parse_tool_call(content, [t["name"] for t in tool_list])
                if call:
                    name, args = call
                    call_id = "call_" + uuid.uuid4().hex[:20]
                    if stream:
                        self._write_openai_tool_stream(call_id, name, args, model)
                    else:
                        self._json(200, self._openai_tool_response(call_id, name, args, model))
                    return
                if stream:
                    self._begin_sse()
                    base = {"id": "chatcmpl-doubao", "object": "chat.completion.chunk", "created": int(time.time()), "model": model}
                    self._sse_data(dict(base, choices=[{"index": 0, "delta": {"content": content}, "finish_reason": None}]))
                    self._sse_data(dict(base, choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}]))
                    self._end_sse()
                else:
                    self._json(200, {
                        "id": "chatcmpl-doubao",
                        "object": "chat.completion",
                        "created": int(time.time()),
                        "model": model,
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                    })
                return
            if stream:
                gen = doubao_stream(session, text, model_key, extra_params=extra)
                first = next(gen, None)
                if first is None or first.get("type") == "error":
                    raise DoubaoError((first or {}).get("message") or "豆包无响应", 502)
                self._begin_sse()
                self._write_doubao_stream(gen, first, model)
            else:
                parts = []
                for ev in doubao_stream(session, text, model_key, extra_params=extra):
                    if ev.get("type") == "delta":
                        parts.append(ev.get("text") or "")
                    elif ev.get("type") == "error":
                        raise DoubaoError(ev.get("message") or "豆包错误", 502)
                content = "".join(parts)
                self._json(200, {
                    "id": "chatcmpl-doubao",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": model,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                })
        except Exception as exc:  # noqa: BLE001
            status = getattr(exc, "status", None) or 502
            self._json(status, {"error": {"message": str(exc)}})

    def _write_doubao_stream(self, gen, first, model):
        try:
            def emit(ev):
                if ev.get("type") == "delta":
                    chunk = {
                        "id": "chatcmpl-doubao",
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": model,
                        "choices": [{"index": 0, "delta": {"content": ev.get("text") or ""}, "finish_reason": None}],
                    }
                    self._sse_data(chunk)
            emit(first)
            for ev in gen:
                if ev.get("type") == "delta":
                    emit(ev)
                elif ev.get("type") == "error":
                    raise DoubaoError(ev.get("message") or "豆包错误", 502)
            done = {
                "id": "chatcmpl-doubao",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
            self._sse_data(done)
            self._end_sse()
        except Exception:
            self.close_connection = True


def create_doubao_server(host: str, port: int, plugin) -> DoubaoProxyServer:
    return DoubaoProxyServer((host, int(port)), plugin)
