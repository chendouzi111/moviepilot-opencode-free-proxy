"""opencode-free-proxy — Hermes plugin that runs the local OpenCode free-model proxy.

Starts a loopback-only OpenAI-compatible server on 127.0.0.1:18789 (configurable via
OPENCODE_FREE_PROXY_PORT) when the plugin is loaded. The matching model provider
plugin (`opencode-free`) points Hermes at http://127.0.0.1:18789/v1.
"""
from __future__ import annotations

import logging
import os
import threading

logger = logging.getLogger(__name__)

DEFAULT_PORT = 18789
_server = None
_thread = None
_lock = threading.Lock()


def _ensure_proxy() -> None:
    """Start the local proxy once per process (ignore if the port is already bound)."""
    global _server, _thread
    with _lock:
        if _thread is not None and _thread.is_alive():
            return
        try:
            port = int(os.environ.get("OPENCODE_FREE_PROXY_PORT", str(DEFAULT_PORT)))
        except ValueError:
            port = DEFAULT_PORT
        try:
            from . import opencode_proxy
        except Exception:  # pragma: no cover
            import opencode_proxy  # type: ignore
        try:
            server = opencode_proxy.create_server("127.0.0.1", port)
        except OSError as error:
            logger.warning("OpenCode free proxy could not bind 127.0.0.1:%s: %s", port, error)
            return
        thread = threading.Thread(
            target=server.serve_forever,
            name=f"opencode-free-proxy-{port}",
            daemon=True,
        )
        thread.start()
        _server = server
        _thread = thread
        logger.info("OpenCode free proxy started at http://127.0.0.1:%s/v1", port)


def register(ctx) -> None:
    """Hermes plugin entry point: start the loopback proxy service."""
    _ensure_proxy()
