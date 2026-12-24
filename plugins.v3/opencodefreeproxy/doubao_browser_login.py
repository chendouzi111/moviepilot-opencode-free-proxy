"""Doubao web QR login via the real browser (Playwright/Chromium already in MoviePilot).

This avoids the passport QR endpoint's anti-bot / signature checks: the plugin opens
the actual doubao.com login modal, screenshots its QR, and watches the browser
cookies until login completes.
"""
from __future__ import annotations

import base64
import glob
import os
import threading
import time
from typing import Any, Dict, Optional

from .doubao_qr_login import generate_device_params

CHROMIUM_GLOBS = (
    "/moviepilot/.cloakbrowser/chromium-*/chrome",
    "/root/.cache/ms-playwright/chromium-*/chrome-linux/chrome",
    "/usr/bin/chromium",
    "/usr/bin/google-chrome",
)


def find_chromium() -> Optional[str]:
    env = os.environ.get("DOUBAO_CHROMIUM") or os.environ.get("CHROMIUM_EXECUTABLE")
    if env and os.path.exists(env):
        return env
    for pattern in CHROMIUM_GLOBS:
        found = sorted(glob.glob(pattern))
        if found:
            return found[-1]
    return None


class BrowserDoubaoQRManager:
    def __init__(self, on_done):
        self._lock = threading.RLock()
        self._thread: Optional[threading.Thread] = None
        self._cancel = threading.Event()
        self.state = "idle"
        self.message = ""
        self.error = ""
        self.qr_bytes = b""
        self.last_error = ""
        self.on_done = on_done
        self._started_at = 0.0

    def snapshot(self) -> Dict[str, Any]:
        qr_b64 = base64.b64encode(self.qr_bytes).decode("ascii") if self.qr_bytes else ""
        return {
            "state": self.state,
            "message": self.message,
            "error": self.error,
            "running": bool(self._thread and self._thread.is_alive()),
            "qr_image": ("data:image/png;base64," + qr_b64) if qr_b64 else "",
            "last_response": {"browser": True, "state": self.state},
        }

    def start(self) -> Dict[str, Any]:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return self.snapshot()
            self.qr_bytes = b""
            self.error = ""
            self.state = "fetching_qr"
            self.message = "正在打开豆包登录页..."
            self._cancel.clear()
            self._started_at = time.time()
            self._thread = threading.Thread(target=self._run, name="DoubaoBrowserLogin", daemon=True)
            self._thread.start()
            for _ in range(600):
                if self.qr_bytes or not self._thread.is_alive():
                    break
                time.sleep(0.1)
            return self.snapshot()

    def cancel(self) -> None:
        self._cancel.set()

    def restart(self) -> Dict[str, Any]:
        """Cancel the current QR (if any) and immediately generate a fresh one."""
        self.cancel()
        th = self._thread
        if th is not None and th.is_alive():
            try:
                th.join(timeout=6.0)
            except Exception:
                pass
        self._thread = None
        self.qr_bytes = b""
        return self.start()

    def _set_state(self, state: str, message: str) -> None:
        self.state = state
        self.message = message

    def _run(self) -> None:
        exe = find_chromium()
        if not exe:
            self.state = "error"
            self.error = "未找到 Chromium，无法显示豆包登录二维码"
            self.message = self.error
            return
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:  # noqa: BLE001
            self.state = "error"
            self.error = f"Playwright 不可用：{exc}"
            self.message = self.error
            return
        browser = None
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    executable_path=exe,
                    headless=True,
                    args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
                )
                context = browser.new_context(
                    viewport={"width": 1280, "height": 900},
                    locale="zh-CN",
                    timezone_id="Asia/Shanghai",
                )
                page = context.new_page()
                page.goto("https://www.doubao.com/chat/", wait_until="domcontentloaded", timeout=60000)
                time.sleep(5.0)

                def close_promo():
                    page.evaluate("""() => {
                        for (const e of document.querySelectorAll('button')) {
                            const t = (e.innerText || '').trim();
                            const a = (e.getAttribute('aria-label') || '').trim();
                            if (a === '关闭' || a.toLowerCase() === 'close' || t === '关闭' || t === '×' || t === '✕') {
                                if (e.offsetParent !== null) e.click();
                            }
                        }
                    }""")

                close_promo()
                time.sleep(1.0)
                # Open login modal using the real login button. Keep the default Doubao/Feishu QR tab.
                page.evaluate("""() => { const e = document.querySelector('[data-testid=to_login_button]') || [...document.querySelectorAll('button,span,div')].find(x => (x.innerText||'').trim()==='登录' && x.offsetParent!==null); if (e) e.click(); }""")
                time.sleep(2.0)
                # Accept user agreement / privacy prompt if present; do NOT click the Douyin one-click login link.
                try:
                    page.evaluate("""() => { for (const e of document.querySelectorAll('button,div,span')) { const t=(e.innerText||'').trim(); if (t==='同意并继续'||t==='同意并登录'||t==='同意') { if (e.offsetParent!==null) { e.click(); return; } } } }""")
                except Exception:
                    pass
                time.sleep(1.0)
                qr = page.locator("[data-testid=qrcode_image]")
                for attempt in range(3):
                    try:
                        qr.first.wait_for(state="visible", timeout=10000)
                        break
                    except Exception:
                        close_promo()
                        page.evaluate("""() => { const e = document.querySelector('[data-testid=to_login_button]') || [...document.querySelectorAll('button,span,div')].find(x => (x.innerText||'').trim()==='登录' && x.offsetParent!==null); if (e) e.click(); }""")
                        time.sleep(2.0)
                        try:
                            page.evaluate("""() => { for (const e of document.querySelectorAll('button,div,span')) { const t=(e.innerText||'').trim(); if (t==='同意并继续'||t==='同意并登录'||t==='同意') { if (e.offsetParent!==null) { e.click(); return; } } } }""")
                        except Exception:
                            pass
                        time.sleep(1.0)
                # Make sure no promotional overlay is covering the QR before taking the screenshot.
                topmost = False
                for _ in range(6):
                    topmost = page.evaluate("""() => { const el=document.querySelector('[data-testid=qrcode_image]'); if(!el) return false; const r=el.getBoundingClientRect(); const top=document.elementFromPoint(r.left+r.width/2, r.top+r.height/2); return !!top && (top===el || el.contains(top)); }""")
                    if topmost:
                        break
                    close_promo()
                    time.sleep(1.0)
                if not topmost:
                    raise RuntimeError("豆包登录二维码被弹窗遮挡")
                bbox = qr.first.bounding_box()
                if not bbox or bbox.get("width", 0) < 50 or bbox.get("height", 0) < 50:
                    raise RuntimeError("豆包登录二维码尺寸异常")
                self.qr_bytes = page.screenshot(clip=bbox)
                self._set_state("waiting_scan", "请用豆包 App 扫码并确认登录")
                deadline = time.time() + 150
                while not self._cancel.is_set() and time.time() < deadline:
                    cookies = {}
                    for c in context.cookies():
                        domain = str(c.get("domain") or "")
                        if "doubao.com" in domain:
                            cookies[str(c.get("name"))] = str(c.get("value") or "")
                    if cookies.get("sessionid") or cookies.get("sessionid_ss") or cookies.get("sid_tt"):
                        self._set_state("confirmed", "登录成功")
                        device = generate_device_params()
                        self.on_done(cookies, device)
                        return
                    time.sleep(1.5)
                if self._cancel.is_set():
                    self._set_state("cancelled", "已取消")
                else:
                    self._set_state("expired", "二维码已过期，请刷新")
                    self.error = "二维码已过期"
        except Exception as exc:  # noqa: BLE001
            self.state = "error"
            self.error = str(exc)[:300]
            self.message = f"浏览器登录失败：{self.error}"
        finally:
            try:
                if browser is not None:
                    browser.close()
            except Exception:
                pass
