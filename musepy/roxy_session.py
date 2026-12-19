"""
Roxy 环境会话管理

一个账号对应一个 Roxy Profile：
  create_profile → open_profile → 挂接 Selenium → 页面内 fetch 走协议 → 导出快照 → 关闭（默认保留环境）

恢复时优先复用数据库里记录的 roxy_profile_id；环境不存在则按快照重建并写回 Cookie/存储。
"""

from __future__ import annotations

import json
import os
import time
from typing import Callable

from .browser_transport import MUSE_BASE, BrowserSession
from .roxy_client import RoxyBrowserClient, RoxyError, RoxyOpenResult, proxy_url_to_roxy_info

_STORAGE_GET_JS = """
const s = window.%s;
const out = {};
for (let i = 0; i < s.length; i++) {
  const k = s.key(i);
  out[k] = s.getItem(k);
}
return out;
"""

_STORAGE_SET_JS = """
const data = arguments[0] || {};
const s = window.%s;
for (const k in data) {
  if (Object.prototype.hasOwnProperty.call(data, k)) {
    s.setItem(k, String(data[k]));
  }
}
return true;
"""

_COOKIE_KEYS = ("domain", "path", "secure", "httpOnly", "expiry", "sameSite")


def build_roxy_driver(open_result: RoxyOpenResult):
    """根据 open_profile 的返回构造 Selenium WebDriver。"""
    try:
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
    except ImportError as e:  # pragma: no cover - 依赖缺失时给出明确提示
        raise RoxyError("缺少 selenium：请执行 pip install -r requirements.txt") from e

    if open_result.webdriver_url:
        return webdriver.Remote(command_executor=open_result.webdriver_url, options=Options())

    debugger = (open_result.debugger_address or "").strip()
    if not debugger:
        raise RoxyError(
            "Roxy open 未返回 webdriver 或 debuggerAddress："
            f"{json.dumps(open_result.raw, ensure_ascii=False)[:300]}"
        )

    opts = Options()
    opts.add_experimental_option("debuggerAddress", debugger)
    raw = open_result.raw or {}
    data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
    driver_path = str(data.get("driver") or raw.get("driver") or "").strip()
    if driver_path and os.path.isfile(driver_path):
        from selenium.webdriver.chrome.service import Service
        return webdriver.Chrome(service=Service(driver_path), options=opts)
    return webdriver.Chrome(options=opts)


def _read_storage(driver, kind: str) -> dict:
    try:
        data = driver.execute_script(_STORAGE_GET_JS % kind)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_storage(driver, kind: str, data: dict) -> None:
    if not data:
        return
    try:
        driver.execute_script(_STORAGE_SET_JS % kind, data)
    except Exception:
        pass


def snapshot_from_driver(driver) -> dict:
    """导出当前浏览器环境的可恢复快照。"""
    cookies: list[dict] = []
    try:
        cookies = [dict(c) for c in (driver.get_cookies() or []) if isinstance(c, dict)]
    except Exception:
        cookies = []

    cookie_map: dict[str, str] = {}
    cookie_exp: dict[str, int] = {}
    for c in cookies:
        name = str(c.get("name") or "")
        if not name:
            continue
        cookie_map[name] = str(c.get("value") or "")
        exp = c.get("expiry", c.get("expires"))
        try:
            if exp is not None and int(exp) > 0:
                cookie_exp[name] = int(exp)
        except (TypeError, ValueError):
            pass

    user_agent = ""
    current_url = ""
    try:
        user_agent = str(driver.execute_script("return navigator.userAgent;") or "")
    except Exception:
        pass
    try:
        current_url = str(driver.current_url or "")
    except Exception:
        pass

    return {
        "cookies": cookies,
        "cookie_map": cookie_map,
        "cookie_exp": cookie_exp,
        "local_storage": _read_storage(driver, "localStorage"),
        "session_storage": _read_storage(driver, "sessionStorage"),
        "user_agent": user_agent,
        "url": current_url,
        "captured_at": int(time.time()),
    }


def apply_snapshot_to_driver(driver, snapshot: dict | None, base_url: str = MUSE_BASE) -> None:
    """把数据库快照写回浏览器：先清空站点旧 Cookie，再写 Cookie 与存储。"""
    snapshot = snapshot or {}
    # 用同源轻量文本页建立上下文，避免恢复会话时整页加载首页资源。
    driver.get(base_url.rstrip("/") + "/robots.txt")
    try:
        driver.delete_all_cookies()
    except Exception:
        pass

    for c in snapshot.get("cookies") or []:
        if not isinstance(c, dict):
            continue
        name, value = c.get("name"), c.get("value")
        if not name or value is None:
            continue
        payload = {"name": str(name), "value": str(value), "path": c.get("path") or "/"}
        for key in _COOKIE_KEYS:
            if key in c and c[key] not in (None, ""):
                payload[key] = c[key]
        try:
            driver.add_cookie(payload)
        except Exception:
            continue

    _write_storage(driver, "localStorage", snapshot.get("local_storage") or {})
    _write_storage(driver, "sessionStorage", snapshot.get("session_storage") or {})


def snapshot_from_profile_cookies(profile) -> dict:
    """旧数据没有 browser_snapshot 时，用 Profile 里的 cookie 映射兜底。"""
    cookies = []
    for name, value in (getattr(profile, "cookies", None) or {}).items():
        if not name or value is None:
            continue
        item = {"name": str(name), "value": str(value), "domain": ".muse.ai", "path": "/"}
        exp = (getattr(profile, "cookies_exp", None) or {}).get(name)
        if exp:
            item["expiry"] = int(exp)
        cookies.append(item)
    return {"cookies": cookies}


class RoxySession:
    """一次账号运行对应的 Roxy 环境生命周期，默认关闭窗口但保留环境。"""

    def __init__(
        self,
        client: RoxyBrowserClient,
        *,
        driver_factory: Callable[[RoxyOpenResult], object] | None = None,
        keep_profile: bool = True,
        close_on_exit: bool = True,
        base_url: str = MUSE_BASE,
        script_timeout: int = 60,
    ):
        self.client = client
        self.driver_factory = driver_factory or build_roxy_driver
        self.keep_profile = bool(keep_profile)
        self.close_on_exit = bool(close_on_exit)
        self.base_url = base_url
        self.script_timeout = script_timeout

        self.profile_id: str = ""
        self.open_result: RoxyOpenResult | None = None
        self.driver = None
        self.transport: BrowserSession | None = None
        self.created_by_run = False
        self.closed = False

    # ---------- 生命周期 ----------

    def create(
        self,
        *,
        name: str = "",
        os_name: str = "",
        proxy_info: dict | None = None,
        proxy_url: str = "",
        profile_id: str = "",
    ) -> str:
        """创建本轮账号的 Roxy 环境；传入 profile_id 时直接复用。"""
        if profile_id:
            self.profile_id = str(profile_id)
            self.created_by_run = False
            return self.profile_id
        self.profile_id = self.client.create_profile(
            name=name or self.client.random_profile_name("muse"),
            os_name=os_name or self.client.pick_os(),
            proxy_info=proxy_info,
            proxy_url=proxy_url,
        )
        self.created_by_run = True
        return self.profile_id

    def open(self, profile_id: str = "", *, headless: bool | None = None) -> RoxyOpenResult:
        pid = profile_id or self.profile_id
        if not pid:
            raise RoxyError("尚未创建 Roxy 环境")
        self.profile_id = str(pid)
        self.open_result = self.client.open_profile(self.profile_id, headless=headless)
        return self.open_result

    def attach(self):
        """挂接 Roxy 浏览器并构造页面内 fetch 传输层。"""
        if self.open_result is None:
            raise RoxyError("请先调用 open()")
        if self.driver is None:
            self.driver = self.driver_factory(self.open_result)
        try:
            self.driver.set_script_timeout(self.script_timeout)
        except Exception:
            pass
        self.transport = BrowserSession(self.driver, base_url=self.base_url, timeout=self.script_timeout)
        self.transport.adapter.prepare()
        return self.transport

    def snapshot(self) -> dict:
        if self.driver is None:
            return {}
        return snapshot_from_driver(self.driver)

    def close(self, *, delete_profile: bool = False) -> None:
        if self.closed:
            return
        self.closed = True
        if self.driver is not None:
            try:
                self.driver.quit()
            except Exception:
                pass
        if self.profile_id and self.close_on_exit:
            try:
                self.client.close_profile(self.profile_id)
            except Exception:
                pass
        if delete_profile and self.profile_id and not self.keep_profile:
            try:
                self.client.delete_profile(self.profile_id)
            except Exception:
                pass

    def purge_profile(self) -> None:
        """显式删除 Roxy 环境（不再用于常规流程）。"""
        if not self.profile_id:
            return
        try:
            self.client.close_profile(self.profile_id)
        except Exception:
            pass
        self.client.delete_profile(self.profile_id)
        self.keep_profile = False

    def __enter__(self) -> RoxySession:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


def resolve_profile_proxy_info(profile, client: RoxyBrowserClient) -> dict | None:
    if getattr(profile, "roxy_proxy_info", None):
        return dict(profile.roxy_proxy_info)
    proxy_url = getattr(profile, "proxy_url", "")
    if not proxy_url:
        return None
    return proxy_url_to_roxy_info(proxy_url, client.cfg.proxy_check_channel)


def restore_roxy_session(
    store,
    identifier: str,
    *,
    roxy_client: RoxyBrowserClient | None = None,
    cfg: dict | None = None,
    headless: bool | None = None,
    reuse_profile: bool = True,
    apply_snapshot: bool = True,
    driver_factory: Callable[[RoxyOpenResult], object] | None = None,
    profile_store_save: bool = True,
) -> tuple[object, RoxySession, BrowserSession]:
    """
    从数据库提取 Profile 并恢复 Roxy 环境。

    - 复用已有 roxy_profile_id 打开；打开失败或未记录时，按保存的 OS/代理重建环境并写回快照。
    - 返回 (profile, session, transport)。调用方负责 session.close()。
    """
    profile = store.get(identifier)
    if not profile:
        raise KeyError(f"未找到 Profile: {identifier}")

    client = roxy_client or RoxyBrowserClient.from_config(cfg or {})
    session = RoxySession(client, driver_factory=driver_factory, keep_profile=True)
    opened = False

    if reuse_profile and profile.roxy_profile_id:
        try:
            session.create(profile_id=profile.roxy_profile_id)
            session.open(headless=headless)
            opened = True
        except RoxyError:
            opened = False
            session.profile_id = ""
            session.open_result = None

    if not opened:
        proxy_info = resolve_profile_proxy_info(profile, client)
        session.create(
            name=profile.roxy_profile_name or client.random_profile_name("muse"),
            os_name=profile.roxy_os or client.pick_os(),
            proxy_info=proxy_info,
            proxy_url=getattr(profile, "proxy_url", "") or "",
        )
        profile.roxy_profile_name = profile.roxy_profile_name or session.profile_id
        session.open(headless=headless)

    transport = session.attach()
    if apply_snapshot:
        snapshot = profile.browser_snapshot or snapshot_from_profile_cookies(profile)
        try:
            # 写回 Cookie、localStorage 与 sessionStorage
            apply_snapshot_to_driver(session.driver, snapshot, base_url=session.base_url)
        except Exception:
            # 环境自身可能已保留 Cookie；快照写入失败不阻断恢复
            try:
                transport.apply_snapshot(snapshot)
            except Exception:
                pass
        transport.refresh_cookies()

    profile.driver = "roxy"
    profile.roxy_profile_id = session.profile_id
    profile.browser_status = "open"
    profile.last_opened_at = int(time.time())
    if session.client.cfg.workspace_id:
        profile.roxy_workspace_id = session.client.cfg.workspace_id
    if profile_store_save:
        store.save(profile)
    return profile, session, transport
