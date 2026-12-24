"""OpenCodeFreeProxy：在 MoviePilot 容器本机启动 OpenCode 免费模型 OpenAI 兼容中转。

只监听 127.0.0.1，把普通 OpenAI Chat Completions 请求补齐 OpenCode 客户端所需的
请求头、系统提示与工具定义，转发到 opencode.ai 免费模型 deepseek-v4.1-flash-free。
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from fastapi import Depends

from app.plugins import _PluginBase
from app.schemas.token import TokenPayload
from app.sdk.logging import logger
from app.sdk.security import verify_token


class OpenCodeFreeProxy(_PluginBase):
    """OpenCode 免费模型本地中转插件。"""

    plugin_name = "OpenCode 免费模型中转"
    plugin_desc = "本机 OpenAI 兼容中转：支持 OpenCode 免费模型、豆包网页版扫码登录免费模型（ds-4.1-1214），并可配置火山方舟 API 作为备用。"
    plugin_icon = "opencodefreeproxy.png"
    plugin_version = "1.1.3"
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
    _doubao_enabled = False
    _doubao_port = 8788
    _doubao_model_key = "person-deepseek-v4-1-flash-261214"
    _ark_api_key = ""
    _ark_model = "deepseek-v4-1-flash-261214"
    _ark_base_url = "https://ark.cn-beijing.volces.com/api/v3"
    _doubao_server = None
    _doubao_thread: Optional[threading.Thread] = None
    _doubao_running = False
    _doubao_last_error = ""
    _doubao_session_data: Dict[str, Any] = {}
    _doubao_qr = None
    _doubao_lock = threading.RLock()

    def init_plugin(self, config: Optional[dict] = None):
        """读取配置并按需启动/停止本地中转服务。"""
        self.stop_service()
        self._enabled = False
        self._port = 8787
        self._running = False
        self._last_error = ""
        self._doubao_enabled = False
        self._doubao_port = 8788
        self._doubao_model_key = "person-deepseek-v4-1-flash-261214"
        self._ark_api_key = ""
        self._ark_model = "deepseek-v4-1-flash-261214"
        self._ark_base_url = "https://ark.cn-beijing.volces.com/api/v3"
        self._doubao_running = False
        self._doubao_last_error = ""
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
        self._doubao_enabled = bool(config.get("doubao_enabled", True))
        try:
            dport = int(config.get("doubao_port") or 8788)
        except (TypeError, ValueError):
            dport = 0
        if dport < 1 or dport > 65535:
            self._doubao_last_error = "豆包端口必须是 1-65535"
            self._doubao_enabled = False
            logger.error(f"OpenCode 免费模型中转：豆包端口配置无效：{config.get('doubao_port')}")
        else:
            self._doubao_port = dport
        self._doubao_model_key = str(config.get("doubao_model_key") or "person-deepseek-v4-1-flash-261214").strip()
        self._ark_api_key = str(config.get("ark_api_key") or "").strip()
        self._ark_model = str(config.get("ark_model") or "deepseek-v4-1-flash-261214").strip()
        self._ark_base_url = str(config.get("ark_base_url") or "https://ark.cn-beijing.volces.com/api/v3").strip()
        try:
            session = self.get_data("doubao_session") or {}
            self._doubao_session_data = session if isinstance(session, dict) else {}
        except Exception:  # noqa: BLE001
            self._doubao_session_data = {}
        if self._enabled:
            self._start_server()
        if self._doubao_enabled:
            self._start_doubao_server()

    def get_state(self) -> bool:
        return self._enabled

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

    def _start_doubao_server(self) -> None:
        """启动豆包/方舟本地中转（127.0.0.1:doubao_port）。"""
        with self._doubao_lock:
            if self._doubao_running and self._doubao_thread and self._doubao_thread.is_alive():
                return
            try:
                try:
                    from . import doubao_proxy
                except Exception:  # pragma: no cover
                    import doubao_proxy  # type: ignore
                server = doubao_proxy.create_doubao_server("127.0.0.1", self._doubao_port, self)
                thread = threading.Thread(
                    target=server.serve_forever,
                    name=f"DoubaoFreeProxy-{self._doubao_port}",
                    daemon=True,
                )
                thread.start()
                self._doubao_server = server
                self._doubao_thread = thread
                self._doubao_running = True
                self._doubao_last_error = ""
                logger.info(f"OpenCode 免费模型中转：豆包中转已启动 http://127.0.0.1:{self._doubao_port}/v1")
            except Exception as error:  # noqa: BLE001
                self._doubao_server = None
                self._doubao_thread = None
                self._doubao_running = False
                self._doubao_last_error = str(error)[:200]
                logger.error(f"OpenCode 免费模型中转：豆包中转启动失败：{error}")

    def _doubao_session(self) -> Dict[str, Any]:
        return self._doubao_session_data if isinstance(self._doubao_session_data, dict) else {}

    def _get_doubao_model_key(self) -> str:
        return self._doubao_model_key or "person-deepseek-v4-1-flash-261214"

    def _get_ark_api_key(self) -> str:
        return self._ark_api_key or ""

    def _get_ark_model(self) -> str:
        return self._ark_model or "deepseek-v4-1-flash-261214"

    def _get_ark_base_url(self) -> str:
        return self._ark_base_url or "https://ark.cn-beijing.volces.com/api/v3"

    def _on_doubao_login(self, cookies: Dict[str, str], device_params: Dict[str, str]) -> None:
        session = {"cookies": dict(cookies or {}), "device_params": dict(device_params or {}), "created_at": time.time()}
        self._doubao_session_data = session
        try:
            self.save_data("doubao_session", session)
        except Exception as error:  # noqa: BLE001
            logger.error(f"OpenCode 免费模型中转：保存豆包登录态失败：{error}")

    def _doubao_qr_manager(self):
        if self._doubao_qr is None:
            try:
                from .doubao_browser_login import BrowserDoubaoQRManager, find_chromium
                if find_chromium() is None:
                    raise RuntimeError("no chromium")
                self._doubao_qr = BrowserDoubaoQRManager(self._on_doubao_login)
            except Exception:  # noqa: BLE001
                try:
                    from . import doubao_proxy
                except Exception:  # pragma: no cover
                    import doubao_proxy  # type: ignore
                self._doubao_qr = doubao_proxy.DoubaoQRManager(self._on_doubao_login)
        return self._doubao_qr

    def _doubao_status_dict(self) -> Dict[str, Any]:
        session = self._doubao_session()
        cookies = session.get("cookies") or {}
        qr = self._doubao_qr.snapshot() if self._doubao_qr is not None else {"state": "idle", "message": "", "error": "", "running": False, "qr_image": ""}
        return {
            "enabled": self._doubao_enabled,
            "running": bool(self._doubao_running and self._doubao_thread and self._doubao_thread.is_alive()),
            "host": "127.0.0.1",
            "port": self._doubao_port,
            "base_url": f"http://127.0.0.1:{self._doubao_port}/v1",
            "model": "ds-4.1-1214",
            "model_key": self._doubao_model_key,
            "logged_in": bool(cookies.get("sessionid")),
            "qr_state": qr.get("state"),
            "qr_message": qr.get("message"),
            "qr_error": qr.get("error"),
            "ark_configured": bool(self._ark_api_key),
            "ark_model": self._ark_model,
            "last_error": self._doubao_last_error,
        }

    def get_service(self) -> Optional[List[Dict[str, Any]]]:
        """注册守护服务，线程意外退出后自动重启。"""
        try:
            from apscheduler.triggers.interval import IntervalTrigger
        except Exception:  # noqa: BLE001
            return []
        if not (self._enabled or self._doubao_enabled):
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
        if self._enabled and not (self._running and self._thread and self._thread.is_alive()):
            self._start_server()
        if self._doubao_enabled and not (self._doubao_running and self._doubao_thread and self._doubao_thread.is_alive()):
            self._start_doubao_server()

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
        with self._doubao_lock:
            dserver = self._doubao_server
            dthread = self._doubao_thread
            self._doubao_server = None
            self._doubao_thread = None
            self._doubao_running = False
        if self._doubao_qr is not None:
            try:
                self._doubao_qr.cancel()
            except Exception:  # noqa: BLE001
                pass
        if dserver is not None:
            try:
                dserver.shutdown()
            except Exception:  # noqa: BLE001
                pass
            try:
                dserver.server_close()
            except Exception:  # noqa: BLE001
                pass
        if dthread is not None and dthread.is_alive():
            try:
                dthread.join(timeout=3)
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
            with opener.open(request, timeout=90) as response:  # noqa: S310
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
                "data": {"status": error.code, "latency_ms": int((time.time() - started) * 1000)},
            }
        except Exception as error:  # noqa: BLE001
            return {"success": False, "message": f"调用本地中转失败：{error}"}

    def api_doubao_status(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """查询豆包中转状态（管理员）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        return {"success": True, "data": self._doubao_status_dict()}

    def api_doubao_qr_start(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """生成豆包登录二维码（管理员）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        try:
            data = self._doubao_qr_manager().start()
            return {"success": True, "data": data}
        except Exception as error:  # noqa: BLE001
            return {"success": False, "message": f"生成二维码失败：{error}"}

    def api_doubao_qr_status(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """查询豆包扫码登录状态（管理员）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        data = self._doubao_qr_manager().snapshot()
        data["logged_in"] = bool((self._doubao_session().get("cookies") or {}).get("sessionid"))
        return {"success": True, "data": data}

    def api_doubao_qr_debug(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """查看最近一次豆包扫码轮询返回（管理员诊断）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        data = self._doubao_qr_manager().snapshot()
        raw = data.get("last_response")
        if isinstance(raw, dict):
            raw = dict(raw)
            d = raw.get("data")
            if isinstance(d, dict):
                d = dict(d)
                d.pop("qrcode", None)
                raw["data"] = d
        return {"success": True, "data": {"state": data.get("state"), "message": data.get("message"), "last_response": raw}}

    def api_doubao_qr_cancel(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """取消豆包扫码登录（管理员）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        self._doubao_qr_manager().cancel()
        return {"success": True, "data": self._doubao_qr_manager().snapshot()}

    def api_doubao_logout(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """清除已保存的豆包登录态（管理员）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        self._doubao_session_data = {}
        try:
            self.save_data("doubao_session", {})
        except Exception:  # noqa: BLE001
            pass
        return {"success": True, "data": self._doubao_status_dict()}

    def api_doubao_test(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """通过豆包本地中转发送测试消息（管理员）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        if not self._doubao_enabled or not self._doubao_running:
            return {"success": False, "message": "豆包中转未启用或未启动"}
        started = time.time()
        body = json.dumps({
            "model": "ds-4.1-1214",
            "messages": [{"role": "user", "content": "只回复两个字：收到"}],
            "stream": False,
        }, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            f"http://127.0.0.1:{self._doubao_port}/v1/chat/completions",
            data=body, method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer public"},
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=120) as response:  # noqa: S310
                data = json.loads(response.read().decode("utf-8", "replace"))
            reply = ""
            try:
                reply = data["choices"][0]["message"].get("content") or ""
            except Exception:  # noqa: BLE001
                pass
            return {"success": True, "data": {"reply": reply, "latency_ms": int((time.time() - started) * 1000), "body": data}}
        except urllib.error.HTTPError as error:
            raw = error.read().decode("utf-8", "replace")
            try:
                detail = (json.loads(raw).get("error") or {}).get("message") or raw[:300]
            except Exception:  # noqa: BLE001
                detail = raw[:300]
            return {"success": False, "message": f"上游返回 {error.code}：{detail}", "data": {"status": error.code, "latency_ms": int((time.time() - started) * 1000)}}
        except Exception as error:  # noqa: BLE001
            return {"success": False, "message": f"调用豆包中转失败：{error}"}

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
            {"path": "/doubao/status", "endpoint": self.api_doubao_status, "methods": ["GET"], "auth": "bear", "summary": "豆包免费模型中转状态"},
            {"path": "/doubao/qr/start", "endpoint": self.api_doubao_qr_start, "methods": ["POST"], "auth": "bear", "summary": "生成豆包登录二维码"},
            {"path": "/doubao/qr/status", "endpoint": self.api_doubao_qr_status, "methods": ["GET"], "auth": "bear", "summary": "查询豆包扫码登录状态"},
            {"path": "/doubao/qr/cancel", "endpoint": self.api_doubao_qr_cancel, "methods": ["POST"], "auth": "bear", "summary": "取消豆包扫码登录"},
            {"path": "/doubao/qr/debug", "endpoint": self.api_doubao_qr_debug, "methods": ["GET"], "auth": "bear", "summary": "豆包扫码轮询诊断"},
            {"path": "/doubao/logout", "endpoint": self.api_doubao_logout, "methods": ["POST"], "auth": "bear", "summary": "清除豆包登录态"},
            {"path": "/doubao/test", "endpoint": self.api_doubao_test, "methods": ["POST"], "auth": "bear", "summary": "测试豆包免费模型"},
        ]

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """返回插件配置表单与默认值。"""
        return [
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
                                            "label": "启用本地中转服务",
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
                                            "label": "本地端口",
                                            "type": "number",
                                            "placeholder": "8787",
                                            "hint": "默认 8787，对应 Base URL http://127.0.0.1:端口/v1",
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
                            "text": "OpenCode：Base URL http://127.0.0.1:端口/v1；API Key public；模型 deepseek-v4.1-flash-free。免费额度按 IP 限流，频繁请求可能 429。",
                        },
                    },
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
                                            "model": "doubao_enabled",
                                            "label": "启用豆包免费模型中转",
                                            "hint": "豆包网页版扫码登录后使用 ds-4.1-1214；失败可自动切火山方舟备用",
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
                                            "model": "doubao_port",
                                            "label": "豆包本地端口",
                                            "type": "number",
                                            "placeholder": "8788",
                                            "hint": "Base URL http://127.0.0.1:端口/v1；模型 ds-4.1-1214",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "doubao_model_key",
                                            "label": "豆包模型 Key",
                                            "placeholder": "person-deepseek-v4-1-flash-261214",
                                            "hint": "对应豆包 ds-4.1-1214；官方改名时可调整",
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
                                            "model": "ark_api_key",
                                            "label": "火山方舟 API Key（备用）",
                                            "type": "password",
                                            "placeholder": "留空则不启用备用",
                                            "hint": "豆包网页版失败或额度不足时自动切到方舟官方 API",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "ark_model",
                                            "label": "方舟备用模型",
                                            "placeholder": "deepseek-v4-1-flash-261214",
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
                                            "model": "ark_base_url",
                                            "label": "方舟 API 地址",
                                            "placeholder": "https://ark.cn-beijing.volces.com/api/v3",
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
                            "text": "豆包网页版登录：调用 POST /api/v1/plugin/OpenCodeFreeProxy/doubao/qr/start 获取二维码，用豆包 App 扫码确认；登录态保存在插件数据中，Cookie 过期后重新扫码。",
                        },
                    },
                ],
            }
        ], {
            "enabled": False,
            "port": 8787,
            "doubao_enabled": True,
            "doubao_port": 8788,
            "doubao_model_key": "person-deepseek-v4-1-flash-261214",
            "ark_api_key": "",
            "ark_model": "deepseek-v4-1-flash-261214",
            "ark_base_url": "https://ark.cn-beijing.volces.com/api/v3",
        }

    def get_page(self) -> Optional[List[dict]]:
        """返回插件详情页状态说明。"""
        status = self._status_dict()
        if not status["enabled"]:
            content = [
                {
                    "component": "VAlert",
                    "props": {
                        "type": "info",
                        "variant": "tonal",
                        "text": "插件未启用。保存配置并开启后，会在本机启动 OpenAI 兼容中转服务。",
                    },
                }
            ]
        elif status["running"]:
            content = [
                {
                    "component": "VAlert",
                    "props": {
                        "type": "success",
                        "variant": "tonal",
                        "text": f"本地中转运行中：{status['base_url']} · API Key: public · 模型: {status['model']}",
                    },
                },
                {
                    "component": "VAlert",
                    "props": {
                        "type": "info",
                        "variant": "tonal",
                        "text": "服务只监听 127.0.0.1，请勿映射到公网。免费额度按 IP 限流，请求太频繁可能返回 429。测试接口：POST /api/v1/plugin/OpenCodeFreeProxy/proxy/test（管理员）。",
                    },
                },
            ]
        else:
            content = [
                {
                    "component": "VAlert",
                    "props": {
                        "type": "warning",
                        "variant": "tonal",
                        "text": f"本地中转未运行：{status['last_error'] or '未知错误'}",
                    },
                }
            ]
        doubao = self._doubao_status_dict()
        if not doubao["enabled"]:
            content.append({"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": "豆包免费模型中转未启用。"}})
        elif doubao["running"]:
            login_text = "已登录" if doubao["logged_in"] else "未登录（需扫码）"
            ark_text = "已配置方舟备用" if doubao["ark_configured"] else "未配置方舟备用"
            content.append({"component": "VAlert", "props": {"type": "success" if doubao["logged_in"] else "warning", "variant": "tonal", "text": f"豆包中转运行中：{doubao['base_url']} · 模型 ds-4.1-1214 · {login_text} · {ark_text}"}})
            if not doubao["logged_in"]:
                try:
                    snap = self._doubao_qr_manager().start()
                except Exception as error:  # noqa: BLE001
                    snap = {"qr_image": "", "state": "error", "message": str(error)}
                if snap.get("qr_image"):
                    content.append({"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": "请用抖音 App 扫描下方二维码登录豆包；二维码过期时点下面按钮刷新。"}})
                    content.append({"component": "div", "props": {"class": "d-flex justify-center my-4"}, "content": [{"component": "VImg", "props": {"src": snap["qr_image"], "width": 220, "height": 220, "alt": "豆包登录二维码", "class": "rounded"}}]})
                    content.append({"component": "div", "props": {"class": "d-flex justify-center mb-4"}, "content": [{"component": "VBtn", "props": {"color": "primary", "variant": "tonal", "prepend-icon": "mdi-refresh", "href": "javascript:location.reload()"}, "content": "刷新二维码"}]})
                else:
                    content.append({"component": "VAlert", "props": {"type": "warning", "variant": "tonal", "text": f"生成二维码失败：{snap.get('message') or '未知错误'}，请刷新页面重试。"}})
        else:
            content.append({"component": "VAlert", "props": {"type": "warning", "variant": "tonal", "text": f"豆包中转未运行：{doubao['last_error'] or '未知错误'}"}})
        return content

    def get_command(self) -> List[Dict[str, Any]]:
        return []
