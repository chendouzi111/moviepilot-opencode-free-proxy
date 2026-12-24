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
    plugin_desc = "在本机启动 OpenAI 兼容中转，把请求补成 OpenCode 客户端格式，供 MP 内调用 deepseek-v4.1-flash-free 免费模型。"
    plugin_icon = "opencodefreeproxy.png"
    plugin_version = "1.0.0"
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

    def init_plugin(self, config: Optional[dict] = None):
        """读取配置并按需启动/停止本地中转服务。"""
        self.stop_service()
        self._enabled = False
        self._port = 8787
        self._running = False
        self._last_error = ""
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
            return
        self._port = port
        if self._enabled:
            self._start_server()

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
        if self._enabled and not (self._running and self._thread and self._thread.is_alive()):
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
                            "text": "Base URL：http://127.0.0.1:端口/v1；API Key：public；模型：deepseek-v4.1-flash-free。免费额度按 IP 限流，频繁请求可能 429。",
                        },
                    },
                ],
            }
        ], {"enabled": False, "port": 8787}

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
        return content

    def get_command(self) -> List[Dict[str, Any]]:
        return []
