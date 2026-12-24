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
    )
except Exception:  # pragma: no cover
    from anthropic_compat import (
        anthropic_error, anthropic_response, anthropic_stream_events,
        anthropic_to_openai, is_public_auth,
    )

try:
    from . import doubao_qr_login as qr_mod
except Exception:  # pragma: no cover
    import doubao_qr_login as qr_mod

DOUBAO_API_URL = "https://www.doubao.com/chat/completion"
DEFAULT_MODEL_KEY = "person-deepseek-v4-1-flash-261214"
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
}


class DoubaoError(RuntimeError):
    """Doubao upstream error with optional HTTP status."""

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


def resolve_model(model: str, selected_key: str = DEFAULT_MODEL_KEY) -> Tuple[str, str]:
    """Return (display_model, model_item_key). ``ds-4.1-1214`` maps to the selected Doubao model."""
    name = str(model or "ds-4.1-1214").strip()
    key = str(selected_key or "").strip()
    if name in MODEL_ALIASES or name in ("", "ds-4.1-1214", "doubao-free", "doubao"):
        return name or "ds-4.1-1214", key or DEFAULT_MODEL_KEY
    if name.startswith("person-") or name.startswith("seed-") or name in ("0", "3", "5", "9"):
        return name, name
    return name, key or DEFAULT_MODEL_KEY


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
        if name in ("快速", "专家") or key in ("0", "3"):
            continue
        seen.add(key)
        rate = _parse_rate(it.get("tag_list"))
        extra = it.get("model_extra_params") if isinstance(it.get("model_extra_params"), dict) else {}
        effort = it.get("reasoning_effort_config") if isinstance(it.get("reasoning_effort_config"), dict) else {}
        default_level = effort.get("default_level") if effort else None
        label = f"{name} · 免费调用" if rate["free"] else f"{name} · {rate['rate_display']} · 非免费"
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
    """Flatten OpenAI messages into a single Doubao prompt."""
    parts: List[str] = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user")
        content = m.get("content", "")
        if isinstance(content, list):
            texts = []
            for p in content:
                if isinstance(p, dict) and p.get("type") == "text":
                    texts.append(str(p.get("text", "")))
            content = "\n".join(texts)
        content = str(content or "").strip()
        if not content:
            continue
        if role == "system":
            parts.append("系统指令：" + content)
        elif role == "assistant":
            parts.append("助手：" + content)
        else:
            parts.append(content)
    return "\n\n".join(parts).strip()


def _uuid1() -> str:
    return str(uuid.uuid1())


def _query_params(session: Dict[str, Any], model_key: str) -> Dict[str, str]:
    dev = session.get("device_params") or {}
    params = {
        "version_code": "20800",
        "language": "zh",
        "device_platform": "web",
        "doubao_device_platform": "desktop",
        "aid": "582478",
        "os": "windows",
        "real_aid": "582478",
        "pkg_type": "release_version",
        "device_id": str(dev.get("device_id") or "000000000000000"),
        "pc_version": "2.38.7",
        "doubao_pc_version": "2.38.7",
        "web_id": str(dev.get("web_id") or "0000000000000000000"),
        "tea_uuid": str(dev.get("device_id") or "000000000000000"),
        "region": "CN",
        "sys_region": "CN",
        "samantha_web": "1",
        "web_platform": "desktop",
        "use-olympus-account": "1",
        "runtime": "web",
        "runtime_version": "3.48.1",
        "client_platform": "pc_client",
        "chromium_version": DEFAULT_CHROMIUM,
        "channel": "win",
        "fp": str(dev.get("fp") or "verify_local"),
        "web_tab_id": str(uuid.uuid4()),
        "tz_name": "Asia/Shanghai",
    }
    return dict(sorted(params.items()))


def _headers(session: Dict[str, Any]) -> Dict[str, str]:
    cookies = session.get("cookies") or {}
    cookie_text = "; ".join(f"{k}={v}" for k, v in cookies.items())
    return {
        "x-flow-trace": f"04-{secrets.randbits(53):016x}{secrets.randbits(53):016x}-{secrets.randbits(48):016x}-01",
        "sec-ch-ua-platform": '"Windows"',
        "sec-ch-ua": f'"Chromium";v="147", "Not.A/Brand";v="8"',
        "sec-ch-ua-mobile": "?0",
        "agw-js-conv": "str, str",
        "last-event-id": "undefined",
        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36 SamanthaDoubao/2.38.7",
        "content-type": "application/json",
        "accept": "*/*",
        "sec-fetch-site": "cross-site",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
        "referer": "https://www.doubao.com/",
        "accept-encoding": "gzip, deflate",
        "accept-language": "zh-CN,zh;q=0.9",
        "cookie": cookie_text,
        "priority": "u=1, i",
    }


def build_body(text: str, model_key: str, reasoning_level: int = 5, conversation_id: str = "", extra_params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    now_ms = int(time.time() * 1000)
    return {
        "client_meta": {
            "local_conversation_id": f"local_{random.randrange(10 ** 15, 3 * 10 ** 15)}",
            "conversation_id": conversation_id or "",
            "bot_id": DEFAULT_BOT_ID,
            "last_section_id": "",
            "last_message_index": None,
            "local_permissions": [{"permission_name": n, "status": 2} for n in LOCATION_PERMISSIONS],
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
            "agent_mode": 1,
            "tts_switch": False,
            "need_deep_think": 10001,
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
            "conversation_init_option": {"project_id": "", "need_ack_conversation": True},
            "conversation_init_ext": {
                "agent_task_param": "{\"runtime_type\":2,\"sandbox_auth_type\":1}",
                "model_item_key": model_key,
                "reasoning_effort": str(reasoning_level),
                "mode_id": "3",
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
            "is_old_user": True,
            "queue_client_state": {"queue_enabled": True, "queue_is_empty": True, "queue_submit_mode": 2},
            "recovery_option": {"is_recovery": False, "req_create_time_sec": now_ms // 1000, "append_sse_event_scene": 0},
            "message_storage_type": 0,
            "related_deleted_message_ids": {},
            "connector_info_list": [],
            "model_config": {
                "model_item_key": model_key,
                "model_extra_params": dict(extra_params or {"memory_profile": "300k_230", "total_window_size": "300000"}),
                "reasoning_effort": reasoning_level,
            },
            "aggregate_params": {
                "mention_skill_list": "[]",
                "mention_plugin_list": "[]",
                "mention_ext": "[{}]",
                "conversation_mode": "2",
                "mode_id": "3",
                "model_item_key": model_key,
                "agent_mode": "1",
                "reasoning_effort": str(reasoning_level),
                "provider_id": "",
            },
            "conversation_mode": 2,
        },
        "user_context": [],
        "ext": {
            "use_deep_think": "10001",
            "agent_mode": "1",
            "conversation_init_option": "{\"project_id\":\"\",\"need_ack_conversation\":true}",
            "sub_conv_firstmet_type": "1",
            "collection_id": "",
            "is_finish": "1",
            "commerce_credit_config_enable": "0",
        },
    }


def doubao_stream(session: Dict[str, Any], text: str, model_key: str, reasoning_level: int = 5, extra_params: Optional[Dict[str, Any]] = None) -> Iterator[Dict[str, Any]]:
    """Yield {'type':'delta'|'reasoning'|'error'|'done', ...} from Doubao web."""
    cookies = session.get("cookies") or {}
    if not cookies.get("sessionid"):
        raise DoubaoError("豆包未登录，请先扫码登录", 401)
    body = build_body(text, model_key, reasoning_level, extra_params=extra_params)
    payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    url = f"{DOUBAO_API_URL}?{urllib.parse.urlencode(_query_params(session, model_key))}"
    headers = _headers(session)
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
        self._handle_doubao(plugin, messages, model, stream)

    def _handle_anthropic(self):
        if not is_public_auth(self.headers):
            self._json(401, anthropic_error(401, "invalid x-api-key: use public", "authentication_error"))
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
        text = messages_to_text(openai_body.get("messages") or [])
        stream = bool(body.get("stream", False))
        session = plugin._doubao_session()
        if not text:
            self._json(400, anthropic_error(400, "messages is empty"))
            return
        try:
            if not (session.get("cookies") or {}).get("sessionid"):
                raise DoubaoError("豆包未登录，请先在插件里扫码登录", 401)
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

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                try:
                    for event in anthropic_stream_events(chunks(), original_model):
                        raw = event.encode("utf-8")
                        self.wfile.write(("%x\r\n" % len(raw)).encode() + raw + b"\r\n")
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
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

    def _handle_doubao(self, plugin, messages, model, stream):
        session = plugin._doubao_session()
        _, model_key = resolve_model(model, plugin._get_doubao_model_key())
        meta = plugin._get_doubao_model_meta()
        extra = meta.get("model_extra_params") if isinstance(meta, dict) else None
        text = messages_to_text(messages)
        if not text:
            self._json(400, {"error": {"message": "messages is empty"}})
            return
        try:
            if not session.get("cookies", {}).get("sessionid"):
                raise DoubaoError("豆包未登录，请先在插件里扫码登录", 401)
            if stream:
                gen = doubao_stream(session, text, model_key, extra_params=extra)
                first = next(gen, None)
                if first is None or first.get("type") == "error":
                    raise DoubaoError((first or {}).get("message") or "豆包无响应", 502)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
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
                    raw = ("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode("utf-8")
                    self.wfile.write(("%x\r\n" % len(raw)).encode() + raw + b"\r\n")
                    self.wfile.flush()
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
            raw = ("data: " + json.dumps(done, ensure_ascii=False) + "\n\ndata: [DONE]\n\n").encode("utf-8")
            self.wfile.write(("%x\r\n" % len(raw)).encode() + raw + b"\r\n")
            self.wfile.write(b"0\r\n\r\n"); self.wfile.flush()
        except Exception:
            self.close_connection = True


def create_doubao_server(host: str, port: int, plugin) -> DoubaoProxyServer:
    return DoubaoProxyServer((host, int(port)), plugin)
