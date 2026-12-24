"""免费模型中转：在 MoviePilot 本机启动两个独立的 OpenAI 兼容中转。

- 8787：OpenCode 免费模型 deepseek-v4.1-flash-free
- 8788：豆包网页版免费模型（扫码登录，模型从豆包模型列表选择）
"""
from __future__ import annotations

import html
import json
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
    plugin_desc = "本机两个独立 OpenAI 兼容中转：OpenCode 免费模型（8787）与豆包网页版免费模型（8788，扫码登录、模型从豆包列表选择并标注费率）。"
    plugin_icon = "opencodefreeproxy.png"
    plugin_version = "1.2.0"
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
    _doubao_model_key = "3"
    _doubao_models_cache: List[Dict[str, Any]] = []
    _doubao_models_at = 0.0
    _opencode_test_result: Dict[str, Any] = {}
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
        self._doubao_model_key = "3"
        self._doubao_models_cache = []
        self._doubao_models_at = 0.0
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
        self._doubao_model_key = str(config.get("doubao_model") or config.get("doubao_model_key") or "3").strip()
        if self._doubao_model_key not in ("0", "3"):
            self._doubao_model_key = "3"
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
        """启动豆包本地中转（127.0.0.1:doubao_port）。"""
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
        key = str(self._doubao_model_key or "3").strip()
        return key if key in ("0", "3") else "3"

    def _get_doubao_model_meta(self) -> Dict[str, Any]:
        key = self._get_doubao_model_key()
        for m in self._doubao_models_cache:
            if m.get("model_item_key") == key:
                return m
        return {"model_item_key": key, "name": key, "rate_display": "未知", "free": False}

    def _get_doubao_models(self, force: bool = False, persist: bool = True) -> List[Dict[str, Any]]:
        now = time.time()
        if not force and self._doubao_models_cache and now - self._doubao_models_at < 600:
            return list(self._doubao_models_cache)
        if not persist:
            try:
                cached = self.get_data("doubao_models") or []
                if isinstance(cached, list):
                    cached = [m for m in cached if isinstance(m, dict) and m.get("model_item_key") in ("0", "3")]
                if cached and not force:
                    self._doubao_models_cache = cached
                    self._doubao_models_at = now
                    return list(cached)
            except Exception:  # noqa: BLE001
                pass
        try:
            from .doubao_proxy import fetch_model_list
        except Exception:  # pragma: no cover
            import doubao_proxy  # type: ignore
            fetch_model_list = doubao_proxy.fetch_model_list
        models = fetch_model_list(self._doubao_session())
        if models:
            self._doubao_models_cache = models
            self._doubao_models_at = now
            if persist:
                try:
                    self.save_data("doubao_models", models)
                except Exception:  # noqa: BLE001
                    pass
            if self._get_doubao_model_key() not in [m.get("model_item_key") for m in models]:
                # Keep user's configured key; UI will still show it as current.
                pass
        return models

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
        meta = self._get_doubao_model_meta()
        return {
            "enabled": self._doubao_enabled,
            "running": bool(self._doubao_running and self._doubao_thread and self._doubao_thread.is_alive()),
            "host": "127.0.0.1",
            "port": self._doubao_port,
            "base_url": f"http://127.0.0.1:{self._doubao_port}/v1",
            "model": meta.get("name") or self._doubao_model_key,
            "model_key": self._doubao_model_key,
            "model_rate": meta.get("rate_display") or "未知",
            "model_free": bool(meta.get("free")),
            "models_count": len(self._doubao_models_cache),
            "logged_in": bool(cookies.get("sessionid")),
            "qr_state": qr.get("state"),
            "qr_message": qr.get("message"),
            "qr_error": qr.get("error"),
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
        try:
            threading.Thread(target=self._cleanup_if_uninstalled, daemon=True).start()
        except Exception:  # noqa: BLE001
            pass

    def _cleanup_if_uninstalled(self) -> None:
        """MP 卸载普通插件时不会删除插件数据；延迟确认已从已安装列表移除后清空登录态。"""
        time.sleep(3.0)
        try:
            from app.application.configuration import get_configured_system_config
            from app.schemas.types import SystemConfigKey

            installed = get_configured_system_config().get(SystemConfigKey.UserInstalledPlugins) or []
            if self.__class__.__name__ in installed:
                return
            try:
                self.save_data("doubao_session", {})
            except Exception:  # noqa: BLE001
                pass
            try:
                self.save_data("doubao_models", [])
            except Exception:  # noqa: BLE001
                pass
            logger.info("免费模型中转：检测到插件已卸载，已清空豆包登录态")
        except Exception as error:  # noqa: BLE001
            logger.error(f"免费模型中转：卸载清理检查失败：{error}")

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
        """匿名测试接口：直接返回 OpenCode 上游状态（200 或 429），供插件页按钮查看。"""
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
            with opener.open(request, timeout=90) as response:  # noqa: S310
                code = response.status
                raw = response.read().decode("utf-8", "replace")
            result = {"success": True, "http_status": code, "status": code, "rate_limited": code == 429, "message": "200 正常" if code == 200 else f"HTTP {code}", "latency_ms": int((time.time() - started) * 1000), "body": raw[:1000]}
        except urllib.error.HTTPError as error:
            raw = error.read().decode("utf-8", "replace")
            result = {"success": False, "http_status": error.code, "status": error.code, "rate_limited": error.code == 429, "message": f"HTTP {error.code}" + ("（429 免费额度限流）" if error.code == 429 else ""), "latency_ms": int((time.time() - started) * 1000), "body": raw[:1000]}
        except Exception as error:  # noqa: BLE001
            result = {"success": False, "http_status": 502, "status": 502, "rate_limited": False, "message": f"调用失败：{error}", "latency_ms": int((time.time() - started) * 1000)}
        self._opencode_test_result = dict(result, tested_at=time.strftime("%H:%M:%S"))
        return result

    def api_doubao_qr_image(self) -> Response:
        """匿名二维码图片接口：浏览器打开插件页时加载，刷新时只重新生成二维码。"""
        if (self._doubao_session().get("cookies") or {}).get("sessionid"):
            return Response(status_code=204, headers={"Cache-Control": "no-store"})
        try:
            mgr = self._doubao_qr_manager()
            if hasattr(mgr, "restart"):
                snap = mgr.restart()
            else:
                snap = mgr.start()
            img = snap.get("qr_image") or ""
            if img.startswith("data:image/png;base64,"):
                import base64 as _b64
                data = _b64.b64decode(img.split(",", 1)[1])
                return Response(content=data, media_type="image/png", headers={"Cache-Control": "no-store, max-age=0"})
            return Response(status_code=503, headers={"Cache-Control": "no-store"})
        except Exception as error:  # noqa: BLE001
            logger.error(f"免费模型中转：生成二维码失败：{error}")
            return Response(status_code=503, headers={"Cache-Control": "no-store"})

    def api_doubao_models(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """读取豆包模型列表（管理员）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        try:
            models = self._get_doubao_models(force=True)
            return {"success": True, "data": {"models": models, "selected": self._get_doubao_model_key()}}
        except Exception as error:  # noqa: BLE001
            return {"success": False, "message": f"读取模型列表失败：{error}"}

    def api_doubao_login_poll(self) -> Dict[str, Any]:
        """插件页轮询：自动反馈豆包登录/扫码状态（匿名只读）。"""
        data = self._doubao_status_dict()
        return {"success": True, "data": {
            "logged_in": data.get("logged_in"),
            "qr_state": data.get("qr_state"),
            "qr_message": data.get("qr_message"),
            "model": data.get("model"),
            "model_rate": data.get("model_rate"),
            "model_free": data.get("model_free"),
        }}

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

    def _clear_doubao_login(self) -> None:
        self._doubao_session_data = {}
        self._doubao_models_cache = []
        self._doubao_models_at = 0.0
        if self._doubao_qr is not None:
            try:
                self._doubao_qr.cancel()
            except Exception:  # noqa: BLE001
                pass
        try:
            self.save_data("doubao_session", {})
        except Exception:  # noqa: BLE001
            pass

    def api_doubao_logout(self, payload: TokenPayload = Depends(verify_token)) -> Dict[str, Any]:
        """清除已保存的豆包登录态（管理员）。"""
        if not self._is_admin(payload):
            return {"success": False, "message": "暂不可用"}
        self._clear_doubao_login()
        return {"success": True, "data": self._doubao_status_dict()}

    def api_doubao_logout_ui(self) -> Dict[str, Any]:
        """插件页退出按钮使用：清除登录态，随后需重新扫码。"""
        self._clear_doubao_login()
        return {"success": True, "message": "已退出豆包，请重新扫码登录"}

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
            {"path": "/opencode/test", "endpoint": self.api_opencode_test, "methods": ["GET"], "allow_anonymous": True, "summary": "测试 OpenCode 上游返回 200 还是 429"},
            {"path": "/doubao/qr/image", "endpoint": self.api_doubao_qr_image, "methods": ["GET"], "allow_anonymous": True, "summary": "豆包登录二维码图片（匿名，仅插件页使用）"},
            {"path": "/doubao/login_poll", "endpoint": self.api_doubao_login_poll, "methods": ["GET"], "allow_anonymous": True, "summary": "豆包扫码登录状态轮询"},
            {"path": "/doubao/models", "endpoint": self.api_doubao_models, "methods": ["GET"], "auth": "bear", "summary": "读取豆包模型列表"},
            {"path": "/doubao/status", "endpoint": self.api_doubao_status, "methods": ["GET"], "auth": "bear", "summary": "豆包免费模型中转状态"},
            {"path": "/doubao/qr/start", "endpoint": self.api_doubao_qr_start, "methods": ["POST"], "auth": "bear", "summary": "生成豆包登录二维码"},
            {"path": "/doubao/qr/status", "endpoint": self.api_doubao_qr_status, "methods": ["GET"], "auth": "bear", "summary": "查询豆包扫码登录状态"},
            {"path": "/doubao/qr/cancel", "endpoint": self.api_doubao_qr_cancel, "methods": ["POST"], "auth": "bear", "summary": "取消豆包扫码登录"},
            {"path": "/doubao/qr/debug", "endpoint": self.api_doubao_qr_debug, "methods": ["GET"], "auth": "bear", "summary": "豆包扫码轮询诊断"},
            {"path": "/doubao/logout", "endpoint": self.api_doubao_logout, "methods": ["POST"], "auth": "bear", "summary": "清除豆包登录态"},
            {"path": "/doubao/logout_ui", "endpoint": self.api_doubao_logout_ui, "methods": ["POST"], "allow_anonymous": True, "summary": "插件页退出豆包登录态"},
            {"path": "/doubao/test", "endpoint": self.api_doubao_test, "methods": ["POST"], "auth": "bear", "summary": "测试豆包免费模型"},
        ]

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """返回插件配置表单与默认值。"""
        selected = self._get_doubao_model_key()
        model_items: List[Dict[str, str]] = []
        try:
            models = self._get_doubao_models(force=False, persist=False)
        except Exception:  # noqa: BLE001
            models = []
        for m in models:
            model_items.append({"title": m.get("label") or m.get("name") or m.get("model_item_key"), "value": m.get("model_item_key")})
        if selected and selected not in [i["value"] for i in model_items]:
            model_items.insert(0, {"title": f"当前配置：{selected}（费率未知）", "value": selected})
        if not model_items:
            model_items = [{"title": "请先扫码登录豆包后刷新设置页读取模型列表", "value": selected}]
        hint_model = "模型列表读取自豆包账号；标题已标明费率与是否免费（免费/非免费）。保存后生效。"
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
                            "text": "接口一（OpenCode）：Base URL http://127.0.0.1:8787/v1；API Key public；模型 deepseek-v4.1-flash-free。",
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
                                            "hint": "豆包网页版扫码登录；模型在下方从豆包模型列表选择",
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
                                            "hint": "接口二（豆包）：Base URL http://127.0.0.1:端口/v1",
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
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "doubao_model",
                                            "label": "豆包模型（标明费率/是否免费）",
                                            "items": model_items,
                                            "hint": hint_model,
                                            "persistent-hint": True,
                                            "clearable": False,
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VAlert",
                        "props": {
                            "type": "info",
                            "variant": "tonal",
                            "text": "登录豆包后打开插件页扫码；插件会自动读取豆包模型列表并标注费率。接口二与接口一完全独立，分别调用不同的免费模型。",
                        },
                    },
                ],
            }
        ]
        defaults = {
            "enabled": False,
            "port": 8787,
            "doubao_enabled": True,
            "doubao_port": 8788,
            "doubao_model": selected,
        }
        return form, defaults

    def get_page(self) -> Optional[List[dict]]:
        """返回插件详情页：两套协议配置、一键复制、OpenCode 测试、豆包扫码/自动反馈/退出。"""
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

        # 接口一：OpenCode
        if not status["enabled"]:
            content.append({"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": "接口一（OpenCode）未启用。"}})
        elif status["running"]:
            content.append({"component": "VAlert", "props": {"type": "success", "variant": "tonal", "text": f"接口一（OpenCode）运行中：{status['base_url']} · API Key public · 模型 {status['model']}"}})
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
                "if(el){if(ok){el.innerText='✅ 测试成功：HTTP 200 正常 · '+((d.latency_ms)||0)+' ms';el.style.color='#2e7d32';}"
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
            content.append({"component": "VAlert", "props": {"type": "warning", "variant": "tonal", "text": f"接口一（OpenCode）未运行：{status['last_error'] or '未知错误'}"}})

        # 接口二：豆包
        doubao = self._doubao_status_dict()
        if doubao["logged_in"] and not self._doubao_models_cache:
            try:
                self._get_doubao_models(force=False, persist=True)
                doubao = self._doubao_status_dict()
            except Exception:  # noqa: BLE001
                pass
        if not doubao["enabled"]:
            content.append({"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": "接口二（豆包）未启用。"}})
        elif doubao["running"]:
            free_text = "免费调用" if doubao.get("model_free") else "非免费调用"
            model_text = f"{doubao.get('model') or doubao['model_key']} · 费率 {doubao.get('model_rate') or '未知'} · {free_text}"
            status_type = "success" if doubao["logged_in"] else "warning"
            status_text = (f"接口二（豆包）运行中且已登录：{doubao['base_url']} · 模型：{model_text}" if doubao["logged_in"]
                           else f"接口二（豆包）运行中但未登录：{doubao['base_url']} · 模型 {model_text}")
            content.append({"component": "VAlert", "props": {"id": "doubao-login-status", "type": status_type, "variant": "tonal", "text": status_text}})
            if doubao["logged_in"]:
                logout_js = (
                    "(function(){if(!confirm('确定退出豆包登录？退出后需要重新扫码。'))return false;"
                    "fetch('/api/v1/plugin/OpenCodeFreeProxy/doubao/logout_ui',{method:'POST'}).then(function(){"
                    "var b=document.getElementById('doubao-qr-box');if(b)b.style.display='flex';"
                    "var img=document.getElementById('doubao-qr-img');if(img)img.src='/api/v1/plugin/OpenCodeFreeProxy/doubao/qr/image?t='+Date.now();"
                    "var lo=document.getElementById('doubao-logout-wrap');if(lo)lo.style.display='none';"
                    "var s=document.getElementById('doubao-login-status');if(s)s.innerText='已退出豆包登录，请用豆包 App 扫码登录';"
                    "}).catch(function(){location.reload();});})();return false;"
                )
                logout_html = (
                    f'<div id="doubao-logout-wrap" style="margin:8px 0;"><button type="button" onclick="{esc(logout_js)}" style="padding:8px 14px;border-radius:6px;border:1px solid #c62828;background:#ffebee;color:#c62828;cursor:pointer;font-size:14px;font-weight:600;">退出豆包登录（退出后需重新扫码）</button></div>'
                )
                content.append({"component": "div", "html": logout_html})
                content.append({"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": f"已读取豆包模型列表 {doubao.get('models_count', 0)} 个；当前模型费率以豆包页面标注为准，要更换模型请到插件设置里选择。"}})
            content.append({"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": f"OpenAI 兼容：{doubao['base_url']}（/v1/chat/completions）｜Anthropic 兼容：http://127.0.0.1:{doubao['port']}（/v1/messages）｜API Key：public"}})
            db_openai = f"豆包 · OpenAI 兼容\nBase URL: {doubao['base_url']}\nAPI Key: public\nModel: {doubao['model_key']}\n费率: {doubao.get('model_rate')} / {free_text}"
            db_anthropic = f"豆包 · Anthropic 兼容\nBase URL: http://127.0.0.1:{doubao['port']}\nEndpoint: /v1/messages\nAPI Key: public\nModel: {doubao['model_key']}\n费率: {doubao.get('model_rate')} / {free_text}"
            content.append({"component": "div", "html": copy_block("豆包", db_openai, db_anthropic, "copy-doubao")})
            qr_display = "flex" if not doubao["logged_in"] else "none"
            qr_src = f"/api/v1/plugin/OpenCodeFreeProxy/doubao/qr/image?t={int(time.time())}" if not doubao["logged_in"] else "data:image/gif;base64,R0lGODlhAQABAAAAACw="
            qr_html = """
<div id="doubao-qr-box" style="display:__DISPLAY__;flex-direction:column;align-items:center;margin:10px 0;">
  <img id="doubao-qr-img" src="__SRC__" alt="豆包登录二维码"
       style="width:200px;height:200px;border-radius:8px;background:#fff;"
       onload="(function(){if(window.__doubaoPoll)return;window.__doubaoPoll=setInterval(function(){fetch('/api/v1/plugin/OpenCodeFreeProxy/doubao/login_poll',{cache:'no-store'}).then(function(r){return r.json();}).then(function(d){var x=d&&d.data;if(!x)return;var s=document.getElementById('doubao-login-status');if(x.logged_in){if(s)s.innerText='✅ 豆包登录成功，登录态已保存';var b=document.getElementById('doubao-qr-box');if(b)b.style.display='none';var ok=document.getElementById('doubao-login-success');if(ok)ok.style.display='block';if(window.__doubaoPoll){clearInterval(window.__doubaoPoll);window.__doubaoPoll=null;}}else if(x.qr_state==='scanned'){if(s)s.innerText='已扫码，请在手机上确认登录';}else if(x.qr_state==='expired'){if(s)s.innerText='二维码已过期，请点“刷新二维码”；只刷新二维码不会刷新页面';}}).catch(function(){});},2000);})()">
  <div style="margin:4px 0;color:#666;font-size:12px;">请用豆包 App 扫码并确认登录；登录成功会自动提示</div>
  <button type="button" onclick="document.getElementById('doubao-qr-img').src='/api/v1/plugin/OpenCodeFreeProxy/doubao/qr/image?t='+Date.now();return false;" style="padding:8px 14px;border-radius:6px;border:1px solid #1976d2;background:#e3f2fd;color:#1565c0;cursor:pointer;font-size:14px;">刷新二维码</button>
</div>
<div id="doubao-login-success" style="display:none;margin:8px 0;padding:8px 12px;border-radius:6px;background:#e8f5e9;color:#2e7d32;font-weight:600;">✅ 豆包登录成功，登录态已保存</div>
""".replace("__DISPLAY__", qr_display).replace("__SRC__", qr_src)
            content.append({"component": "div", "html": qr_html})
        else:
            content.append({"component": "VAlert", "props": {"type": "warning", "variant": "tonal", "text": f"接口二（豆包）未运行：{doubao['last_error'] or '未知错误'}"}})

        content.append({"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": "两套协议：OpenAI 兼容与 Anthropic 兼容；两个模型接口互相独立，API Key 固定为 public。接口一端口 8787 调用 OpenCode；接口二端口 8788 调用豆包选中的模型。"}})
        return content

    def get_command(self) -> List[Dict[str, Any]]:
        return []
