"""免费模型中转：在 MoviePilot 本机启动 OpenCode 免费模型本地中转（8787）。

实现参考 Magpie 的 @magpie-community/opencode-zen-free-auth：
- 补齐 OpenCode 客户端请求头（User-Agent、b3/traceparent、project/session id）
- 在 system 消息写入 OpenCode 的 <env> 环境块
- 保留 OpenCode 核心工具（edit/glob/grep/read/shell），非 OpenCode 工具名用 fn_<sha256> 改写
- OpenCode Zen 免费通道按 Bun 的 TLS/请求指纹放行，因此上游请求通过本机 Bun 小助手发出
"""
from __future__ import annotations

import html
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from fastapi import Depends, Response

from app.plugins import _PluginBase
from app.schemas.token import TokenPayload
from app.sdk.logging import logger
from app.sdk.security import verify_token


class OpenCodeFreeProxy(_PluginBase):
    """OpenCode 免费模型本地中转插件。"""

    plugin_name = "免费模型中转"
    plugin_desc = "本机 OpenAI / Anthropic 兼容中转：OpenCode 免费模型 deepseek-v4.1-flash-free（8787）；采用 Magpie opencode-zen-free-auth 的 OpenCode 请求头/环境块/工具改写方案。"
    plugin_icon = "opencodefreeproxy.png"
    plugin_version = "2.0.0"
    plugin_label = "工具,AI,中转"
    plugin_author = "chendouzi"
    author_url = "https://github.com/chendouzi111"
    plugin_config_prefix = "opencodefreeproxy_"
    plugin_order = 102
    auth_level = 1

    _enabled = False
    _port = 8787
    _running = False
    _last_error = ""
    _server = None
    _thread: Optional[threading.Thread] = None
    _lock = threading.RLock()
    _opencode_test_result: Dict[str, Any] = {}
    _bun_path = ""
    _bun_proc = None
    _bun_lock = threading.RLock()
    _bun_running = False
    _bun_last_error = ""

    def init_plugin(self, config: Optional[dict] = None):
        """读取配置并按需启动 Bun 上游助手与本地中转服务。"""
        self.stop_service()
        self._enabled = False
        self._port = 8787
        self._running = False
        self._last_error = ""
        self._bun_path = ""
        if not config:
            return
        self._enabled = bool(config.get("enabled"))
        try:
            port = int(config.get("port") or 8787)
        except (TypeError, ValueError):
            port = 0
        if port < 1 or port > 65535:
            self._last_error = "端口必须是 1-65535"
            self._enabled = False
            logger.error(f"OpenCode 免费模型中转：端口配置无效：{config.get('port')}")
        else:
            self._port = port
        self._bun_path = str(config.get("bun_path") or "").strip()
        if self._enabled:
            self._start_bun_helper()
            self._start_server()

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def _bun_candidates(configured: str = "") -> List[str]:
        candidates = []
        if configured:
            candidates.append(configured)
        env_path = os.environ.get("OPENCODE_BUN_PATH")
        if env_path:
            candidates.append(env_path)
        candidates.extend([
            "/config/opencode-bun/bun",
            "/config/bin/bun",
            os.path.join(os.path.dirname(__file__), "bun"),
        ])
        found = shutil.which("bun")
        if found:
            candidates.append(found)
        return candidates

    def _find_bun(self) -> Optional[str]:
        for candidate in self._bun_candidates(self._bun_path):
            try:
                if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                    return candidate
            except Exception:  # noqa: BLE001
                continue
        return None

    def _bun_health(self) -> bool:
        try:
            req = urllib.request.Request("http://127.0.0.1:8789/healthz", method="GET")
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=1.5) as resp:
                return resp.status == 200
        except Exception:  # noqa: BLE001
            return False

    def _start_bun_helper(self) -> None:
        """启动本机 Bun 上游助手（127.0.0.1:8789）；不可用时退回 Python 直连。"""
        with self._bun_lock:
            if self._bun_proc is not None and self._bun_proc.poll() is None and self._bun_health():
                self._bun_running = True
                return
            if self._bun_health():
                # 已有助手（例如上一次实例或手动启动）在监听
                self._bun_running = True
                self._bun_last_error = ""
                logger.info("OpenCode 免费模型中转：检测到 Bun 上游助手已在运行 (8789)")
                return
            bun = self._find_bun()
            if not bun:
                self._bun_running = False
                self._bun_last_error = "未找到 Bun 运行时"
                logger.warning("OpenCode 免费模型中转：未找到 Bun 运行时，OpenCode 上游可能返回 429；可把 Bun 放到 /config/opencode-bun/bun")
                return
            script = os.path.join(os.path.dirname(__file__), "bun_upstream.js")
            if not os.path.isfile(script):
                self._bun_running = False
                self._bun_last_error = f"缺少 {script}"
                logger.error(f"OpenCode 免费模型中转：{self._bun_last_error}")
                return
            try:
                env = dict(os.environ)
                env["OPENCODE_BUN_PORT"] = "8789"
                log_path = "/config/opencode-bun/helper.log"
                log_file = None
                try:
                    log_file = open(log_path, "ab")
                except Exception:  # noqa: BLE001
                    log_file = subprocess.DEVNULL
                proc = subprocess.Popen(
                    [bun, script],
                    stdout=log_file,
                    stderr=log_file,
                    stdin=subprocess.DEVNULL,
                    env=env,
                    start_new_session=True,
                )
                for _ in range(30):
                    if self._bun_health():
                        self._bun_proc = proc
                        self._bun_running = True
                        self._bun_last_error = ""
                        logger.info(f"OpenCode 免费模型中转：Bun 上游助手已启动 ({bun})")
                        return
                    if proc.poll() is not None:
                        break
                    time.sleep(0.2)
                self._bun_running = False
                self._bun_last_error = "Bun 上游助手启动失败"
                logger.error(f"OpenCode 免费模型中转：{self._bun_last_error}")
                try:
                    proc.terminate()
                except Exception:  # noqa: BLE001
                    pass
            except Exception as error:  # noqa: BLE001
                self._bun_running = False
                self._bun_last_error = str(error)[:200]
                logger.error(f"OpenCode 免费模型中转：启动 Bun 上游助手失败：{error}")

    def _start_server(self) -> None:
        """在本机 127.0.0.1 启动代理服务。"""
        with self._lock:
            if self._running and self._thread and self._thread.is_alive():
                return
            try:
                try:
                    from . import opencode_proxy
                except Exception:  # pragma: no cover
                    import opencode_proxy  # type: ignore
                server = opencode_proxy.create_server("127.0.0.1", self._port)
                thread = threading.Thread(
                    target=server.serve_forever,
                    name=f"OpenCodeFreeProxy-{self._port}",
                    daemon=True,
                )
                thread.start()
                self._server = server
                self._thread = thread
                self._running = True
                self._last_error = ""
                logger.info(f"OpenCode 免费模型中转：已启动 http://127.0.0.1:{self._port}/v1")
            except Exception as error:  # noqa: BLE001
                self._server = None
                self._thread = None
                self._running = False
                self._last_error = str(error)[:200]
                logger.error(f"OpenCode 免费模型中转：启动失败：{error}")

    def get_service(self) -> Optional[List[Dict[str, Any]]]:
        """注册守护服务，线程意外退出后自动重启。"""
        try:
            from apscheduler.triggers.interval import IntervalTrigger
        except Exception:  # noqa: BLE001
            return []
        if not self._enabled:
            return []
        return [
            {
                "id": "OpenCodeFreeProxy.Watchdog",
                "name": "OpenCode 免费模型中转 - 服务守护",
                "trigger": IntervalTrigger(seconds=30),
                "func": self._watchdog,
                "kwargs": {},
            }
        ]

    def _watchdog(self) -> None:
        if not self._enabled:
            return
        if not self._bun_health():
            self._start_bun_helper()
        if not (self._running and self._thread and self._thread.is_alive()):
            self._start_server()

    def stop_service(self) -> None:
        """停止本地代理线程并释放端口。"""
        with self._lock:
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None
            self._running = False
        if server is not None:
            try:
                server.shutdown()
            except Exception:  # noqa: BLE001
                pass
            try:
                server.server_close()
            except Exception:  # noqa: BLE001
                pass
        if thread is not None and thread.is_alive():
            try:
                thread.join(timeout=3)
            except Exception:  # noqa: BLE001
                pass
        with self._bun_lock:
            proc = self._bun_proc
            self._bun_proc = None
            self._bun_running = False
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass

    @staticmethod
    def _is_admin(payload: TokenPayload) -> bool:
        return bool(payload and payload.super_user)

    def _status_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self._enabled,
            "running": bool(self._running and self._thread and self._thread.is_alive()),
            "host": "127.0.0.1",
            "port": self._port,
            "base_url": f"http://127.0.0.1:{self._port}/v1",
            "api_key": "public",
            "model": "deepseek-v4.1-flash-free",
            "bun_helper": bool(self._bun_running or self._bun_health()),
            "bun_error": self._bun_last_error,
            "last_error": self._last_error,
        }

    def api_proxy_status(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """查询本地中转服务状态（管理员）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        return {"success": True, "data": self._status_dict()}

    def api_proxy_test(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """通过本地中转向上游发送一条测试消息（管理员）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        if not self._enabled or not self._running:
            return {"success": False, "message": "插件未启用或本地中转未启动"}
        started = time.time()
        body = json.dumps(
            {
                "model": "deepseek-v4.1-flash-free",
                "messages": [{"role": "user", "content": "只回复两个字：收到"}],
                "stream": False,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        request = urllib.request.Request(
            f"http://127.0.0.1:{self._port}/v1/chat/completions",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer public"},
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=120) as response:  # noqa: S310
                raw = response.read().decode("utf-8", "replace")
            data = json.loads(raw)
            reply = ""
            try:
                reply = data["choices"][0]["message"].get("content") or ""
            except Exception:  # noqa: BLE001
                pass
            return {
                "success": True,
                "data": {
                    "reply": reply,
                    "http_status": 200,
                    "status": 200,
                    "rate_limited": False,
                    "latency_ms": int((time.time() - started) * 1000),
                    "body": data,
                },
            }
        except urllib.error.HTTPError as error:
            raw = error.read().decode("utf-8", "replace")
            try:
                data = json.loads(raw)
                detail = (data.get("error") or {}).get("message") or raw[:300]
            except Exception:  # noqa: BLE001
                detail = raw[:300]
            return {
                "success": False,
                "message": f"上游返回 {error.code}：{detail}",
                "data": {"http_status": error.code, "status": error.code, "rate_limited": error.code == 429, "latency_ms": int((time.time() - started) * 1000)},
            }
        except Exception as error:  # noqa: BLE001
            return {"success": False, "message": f"调用本地中转失败：{error}"}

    def api_opencode_test(self) -> Dict[str, Any]:
        """插件页测试接口：直接返回 OpenCode 上游状态（200 或 429）。"""
        if not self._enabled or not self._running:
            return {"success": False, "http_status": 503, "status": 503, "rate_limited": False, "message": "OpenCode 中转未启动"}
        started = time.time()
        body = json.dumps({"model": "deepseek-v4.1-flash-free", "messages": [{"role": "user", "content": "只回复两个字：收到"}], "stream": False}, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            f"http://127.0.0.1:{self._port}/v1/chat/completions", data=body, method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer public"},
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        result: Dict[str, Any]
        try:
            with opener.open(request, timeout=120) as response:  # noqa: S310
                code = response.status
                raw = response.read().decode("utf-8", "replace")
            preview = ""
            try:
                preview = json.loads(raw)["choices"][0]["message"].get("content") or ""
            except Exception:  # noqa: BLE001
                pass
            result = {"success": True, "http_status": code, "status": code, "rate_limited": code == 429, "message": "200 正常", "reply": preview, "latency_ms": int((time.time() - started) * 1000), "body": raw[:1000]}
        except urllib.error.HTTPError as error:
            raw = error.read().decode("utf-8", "replace")
            result = {"success": False, "http_status": error.code, "status": error.code, "rate_limited": error.code == 429, "message": f"HTTP {error.code}" + ("（429 免费额度限流）" if error.code == 429 else ""), "latency_ms": int((time.time() - started) * 1000), "body": raw[:1000]}
        except Exception as error:  # noqa: BLE001
            result = {"success": False, "http_status": 502, "status": 502, "rate_limited": False, "message": f"调用失败：{error}", "latency_ms": int((time.time() - started) * 1000)}
        self._opencode_test_result = dict(result, tested_at=time.strftime("%H:%M:%S"))
        return result

    def get_api(self) -> List[Dict[str, Any]]:
        """注册状态与测试接口。"""
        return [
            {
                "path": "/proxy/status",
                "endpoint": self.api_proxy_status,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "OpenCode 免费模型中转状态",
            },
            {
                "path": "/proxy/test",
                "endpoint": self.api_proxy_test,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "测试 OpenCode 免费模型中转",
            },
            {"path": "/opencode/test", "endpoint": self.api_opencode_test, "methods": ["GET"], "allow_anonymous": True, "summary": "测试 OpenCode 上游返回 200 还是 429"},
        ]

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """返回插件配置表单与默认值。"""
        form = [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "enabled",
                                            "label": "启用 OpenCode 免费模型中转",
                                            "hint": "仅监听本机 127.0.0.1，不会暴露到公网",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "port",
                                            "label": "OpenCode 本地端口",
                                            "type": "number",
                                            "placeholder": "8787",
                                            "hint": "Base URL http://127.0.0.1:端口/v1；模型 deepseek-v4.1-flash-free",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VAlert",
                        "props": {
                            "type": "info",
                            "variant": "tonal",
                            "text": "Base URL http://127.0.0.1:8787/v1；API Key public；模型 deepseek-v4.1-flash-free。同时提供 OpenAI 兼容（/v1/chat/completions）与 Anthropic 兼容（/v1/messages）。",
                        },
                    },
                    {
                        "component": "VAlert",
                        "props": {
                            "type": "info",
                            "variant": "tonal",
                            "text": "OpenCode Zen 免费通道按 Bun 请求指纹放行；插件会自动启动本机 Bun 上游助手（默认探测 /config/opencode-bun/bun）。",
                        },
                    },
                ],
            }
        ]
        defaults = {
            "enabled": False,
            "port": 8787,
            "bun_path": "",
        }
        return form, defaults

    def get_page(self) -> Optional[List[dict]]:
        """返回插件详情页：复制两套协议配置、页内测试 OpenCode 接口。"""
        def esc(value: Any) -> str:
            return html.escape(str(value), quote=True)

        def copy_block(interface_label: str, openai_text: str, anthropic_text: str, target: str) -> str:
            buttons: List[str] = []
            for proto, text in (("OpenAI", openai_text), ("Anthropic", anthropic_text)):
                label = f"{interface_label} · {proto} 接口"
                js = (
                    "(function(){var t=" + json.dumps(text, ensure_ascii=False) + ";"
                    "var target=" + json.dumps(target, ensure_ascii=False) + ";"
                    "var label=" + json.dumps(label, ensure_ascii=False) + ";"
                    "var show=function(s,color){var el=document.getElementById(target);if(el){el.innerText=s;el.style.display='block';el.style.color=color||'#2e7d32';}};"
                    "var manual=function(){show('自动复制失败，已为你选中文本，请按 Ctrl+C 复制','#c62828');"
                    "var id=target+'-manual';var ta=document.getElementById(id);"
                    "if(!ta){ta=document.createElement('textarea');ta.id=id;ta.setAttribute('readonly','');"
                    "ta.style.cssText='display:block;width:100%;height:90px;margin-top:6px;font-size:12px;padding:6px;border:1px solid #ccc;border-radius:4px;';"
                    "var host=document.getElementById(target);if(host&&host.parentNode)host.parentNode.appendChild(ta);}"
                    "ta.value=t;ta.style.display='block';ta.focus();ta.select();if(ta.setSelectionRange)ta.setSelectionRange(0,t.length);};"
                    "var legacy=function(){var host=document.getElementById(target);var parent=(host&&host.parentNode)||document.body;"
                    "var ta=document.createElement('textarea');ta.value=t;ta.setAttribute('readonly','');"
                    "ta.style.cssText='position:absolute;left:-9999px;top:0;width:1px;height:1px;opacity:0;';parent.appendChild(ta);"
                    "var ok=false;try{ta.focus();ta.select();if(ta.setSelectionRange)ta.setSelectionRange(0,t.length);ok=document.execCommand('copy');}catch(e){ok=false;}"
                    "try{parent.removeChild(ta);}catch(e){}return ok;};"
                    "if(legacy()){show('已复制：'+label,'#2e7d32');return false;}"
                    "if(navigator.clipboard&&navigator.clipboard.writeText){navigator.clipboard.writeText(t).then(function(){show('已复制：'+label,'#2e7d32');}).catch(manual);}else{manual();}"
                    "})();return false;"
                )
                buttons.append(
                    f'<button type="button" onclick="{esc(js)}" style="padding:8px 12px;border-radius:6px;border:1px solid #1976d2;background:#e3f2fd;color:#1565c0;cursor:pointer;font-size:13px;margin:2px;">复制 {esc(label)}</button>'
                )
            return (
                '<div style="margin:8px 0 4px 0;">'
                '<div style="font-size:13px;font-weight:600;margin-bottom:4px;color:#333;">一键复制接口配置（OpenAI 兼容 / Anthropic 兼容）</div>'
                + "".join(buttons)
                + f'<div id="{target}" style="display:none;margin-top:4px;color:#2e7d32;font-size:12px;"></div>'
                + '</div>'
            )

        status = self._status_dict()
        content: List[dict] = []
        if not status["enabled"]:
            content.append({"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": "OpenCode 免费模型中转未启用。"}})
        elif status["running"]:
            content.append({"component": "VAlert", "props": {"type": "success", "variant": "tonal", "text": f"OpenCode 免费模型中转运行中：{status['base_url']} · API Key public · 模型 {status['model']}"}})
            if not status.get("bun_helper"):
                content.append({"component": "VAlert", "props": {"type": "warning", "variant": "tonal", "text": f"Bun 上游助手未运行：{status.get('bun_error') or '未找到 Bun 运行时'}；直连 OpenCode 可能返回 429。请把 Bun 放到 /config/opencode-bun/bun 后重载插件。"}})
            else:
                content.append({"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": "Bun 上游助手运行中：OpenCode Zen 免费通道按 Bun 请求指纹放行。"}})
            content.append({"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": f"OpenAI 兼容：{status['base_url']}（/v1/chat/completions）｜Anthropic 兼容：http://127.0.0.1:{status['port']}（/v1/messages）｜API Key：public"}})
            oc_openai = f"OpenCode · OpenAI 兼容\nBase URL: {status['base_url']}\nAPI Key: public\nModel: {status['model']}"
            oc_anthropic = f"OpenCode · Anthropic 兼容\nBase URL: http://127.0.0.1:{status['port']}\nEndpoint: /v1/messages\nAPI Key: public\nModel: {status['model']}"
            content.append({"component": "div", "html": copy_block("OpenCode", oc_openai, oc_anthropic, "copy-opencode")})
            r = self._opencode_test_result or {}
            if r:
                code = r.get("http_status") or r.get("status")
                if code == 200:
                    initial_text = f"上次测试：HTTP 200 正常 · {r.get('latency_ms', 0)} ms · {r.get('tested_at', '')}"
                    initial_color = "#2e7d32"
                elif code == 429:
                    initial_text = f"上次测试：HTTP 429（免费额度限流）· {r.get('latency_ms', 0)} ms · {r.get('tested_at', '')}"
                    initial_color = "#c62828"
                else:
                    initial_text = f"上次测试：HTTP {code}（{r.get('message') or '失败'}）· {r.get('latency_ms', 0)} ms · {r.get('tested_at', '')}"
                    initial_color = "#c62828"
            else:
                initial_text = "尚未测试。点击上面的测试按钮，结果会立即显示在这里。"
                initial_color = "#555"
            test_js = (
                "(function(){var el=document.getElementById('opencode-test-result');"
                "if(el){el.innerText='正在测试 OpenCode 接口，请稍候...';el.style.color='#555';}"
                "fetch('/api/v1/plugin/OpenCodeFreeProxy/opencode/test',{cache:'no-store'})"
                ".then(function(r){return r.json();}).then(function(d){var code=d.http_status||d.status;var ok=code===200;"
                "if(el){if(ok){el.innerText='✅ 测试成功：HTTP 200 正常 · '+((d.latency_ms)||0)+' ms · 回复：'+((d.reply)||'');el.style.color='#2e7d32';}"
                "else{el.innerText='⚠️ 测试结果：HTTP '+code+(code===429?'（免费额度限流）':'（'+((d.message)||'失败')+'）')+' · '+((d.latency_ms)||0)+' ms';el.style.color='#c62828';}}})"
                ".catch(function(e){if(el){el.innerText='测试失败：'+e;el.style.color='#c62828';}});"
                "})();return false;"
            )
            test_html = (
                '<div style="margin:10px 0;padding:10px 12px;border:2px dashed #f9a825;border-radius:8px;background:#fffde7;">'
                '<div style="font-size:14px;font-weight:700;color:#8d6e00;margin-bottom:6px;">🧪 OpenCode 接口测试（返回 200 正常 / 429 限流）</div>'
                f'<button type="button" onclick="{esc(test_js)}" style="padding:10px 16px;border-radius:6px;border:1px solid #f57f17;background:#ffb300;color:#212121;cursor:pointer;font-size:14px;font-weight:700;">▶ 测试 OpenCode 接口（点击后下方显示结果）</button>'
                f'<div id="opencode-test-result" style="margin-top:8px;font-size:13px;font-weight:600;color:{initial_color};">{esc(initial_text)}</div>'
                '<div style="margin-top:4px;font-size:12px;color:#777;">点击按钮会直接测试并立即显示结果，不需要关闭或重开插件。</div>'
                '</div>'
            )
            content.append({"component": "div", "html": test_html})
        else:
            content.append({"component": "VAlert", "props": {"type": "warning", "variant": "tonal", "text": f"OpenCode 免费模型中转未运行：{status['last_error'] or '未知错误'}"}})

        content.append({"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": "两套协议：OpenAI 兼容与 Anthropic 兼容；API Key 固定为 public；端口 8787。请求会通过本机 Bun 上游助手补齐 OpenCode 客户端指纹后发往 OpenCode Zen 免费通道。"}})
        return content

    def get_command(self) -> List[Dict[str, Any]]:
        return []
