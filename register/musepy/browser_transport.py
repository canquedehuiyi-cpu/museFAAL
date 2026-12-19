"""
Roxy 浏览器内的协议传输层

MuseClient / caa / falco 的调用方式不变，只把底层 session 从 curl_cffi 换成
在 Roxy 页面内执行的 fetch：Cookie、UA、TLS 指纹、IP 出口全部由真实浏览器提供，
请求顺序与请求体仍由协议层决定（不做任何 DOM 操作）。
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass

MUSE_BASE = "https://muse.ai"

_FETCH_JS = """
const cb = arguments[arguments.length - 1];
const url = arguments[0];
const method = arguments[1] || 'GET';
const headers = arguments[2] || {};
const body = arguments[3];
const opts = {
  method: method,
  headers: headers,
  credentials: 'include',
  cache: 'no-store',
};
if (body !== null && body !== undefined) opts.body = body;
fetch(url, opts)
  .then(async (r) => {
    const text = await r.text();
    const hdrs = {};
    try { r.headers.forEach((v, k) => { hdrs[k] = v; }); } catch (e) {}
    cb({status: r.status, text: text, headers: hdrs, url: r.url});
  })
  .catch((e) => cb({error: String((e && e.message) || e)}));
"""


class BrowserTransportError(RuntimeError):
    """浏览器内请求失败"""


@dataclass
class _Cookie:
    name: str
    value: str
    expires: int | float | None = None
    domain: str = ""
    path: str = "/"


class BrowserResponse:
    def __init__(self, status_code: int, text: str = "", url: str = "", headers: dict | None = None):
        self.status_code = int(status_code)
        self.text = text or ""
        self.url = url or ""
        self.headers = headers or {}

    def json(self):
        try:
            return json.loads(self.text)
        except Exception:
            return None


class BrowserCookieJar:
    """兼容 curl_cffi 的 cookies.jar / cookies.set 接口，底层读写浏览器 Cookie。"""

    def __init__(self, driver, domain_hint: str = ".muse.ai"):
        self._driver = driver
        self._domain_hint = domain_hint
        self._cookies: list[_Cookie] = []
        self.refresh()

    def refresh(self) -> None:
        raw = []
        try:
            raw = self._driver.get_cookies() or []
        except Exception:
            raw = []
        items: list[_Cookie] = []
        for c in raw:
            if not isinstance(c, dict):
                continue
            name = str(c.get("name") or "")
            value = str(c.get("value") or "")
            if not name:
                continue
            exp = c.get("expiry", c.get("expires"))
            if exp is not None:
                try:
                    exp = int(exp)
                except (TypeError, ValueError):
                    exp = None
            items.append(_Cookie(
                name=name,
                value=value,
                expires=exp if exp and exp > 0 else None,
                domain=str(c.get("domain") or ""),
                path=str(c.get("path") or "/"),
            ))
        self._cookies = items

    @property
    def jar(self) -> list[_Cookie]:
        return self._cookies

    def get(self, name: str, default: str | None = None) -> str | None:
        for c in self._cookies:
            if c.name == name:
                return c.value
        return default

    def set(self, name: str, value: str, domain: str = ".muse.ai", path: str = "/") -> None:
        if not name:
            return
        cookie = {"name": name, "value": value, "path": path}
        if domain:
            cookie["domain"] = domain
        try:
            self._driver.add_cookie(cookie)
        except Exception as e:
            raise BrowserTransportError(f"写入浏览器 Cookie 失败 {name}: {e}") from e
        self.refresh()

    def as_dict(self) -> dict[str, str]:
        return {c.name: c.value for c in self._cookies}

    def exp_dict(self) -> dict[str, int]:
        return {c.name: int(c.expires) for c in self._cookies if c.expires}


class BrowserDriverAdapter:
    """对 Selenium WebDriver 的最小接口要求：get / execute_async_script / get_cookies 等。"""

    def __init__(self, driver, base_url: str = MUSE_BASE, timeout: int = 60,
                 prepare_path: str | None = None):
        self.driver = driver
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        # 只加载同源轻量文本页建立 origin 与 Cookie，不加载首页的 JS/CSS/图片/字体。
        self.prepare_path = (prepare_path or os.environ.get("MUSE_PREPARE_PATH") or "/robots.txt").strip()
        self._prepared = False
        try:
            driver.set_script_timeout(timeout)
        except Exception:
            pass

    def prepare(self, force: bool = False) -> None:
        if self._prepared and not force:
            return
        path = self.prepare_path
        if not path.startswith("http://") and not path.startswith("https://"):
            path = self.base_url + "/" + path.lstrip("/")
        self.driver.get(path)
        self._prepared = True

    def fetch(self, method: str, url: str, headers: dict | None = None, body: str | None = None) -> dict:
        self.prepare()
        result = self.driver.execute_async_script(_FETCH_JS, url, method.upper(), headers or {}, body)
        if not isinstance(result, dict):
            raise BrowserTransportError(f"浏览器 fetch 返回异常: {result!r}")
        if result.get("error"):
            raise BrowserTransportError(f"浏览器 fetch 失败 {method.upper()} {url}: {result['error']}")
        return result


class BrowserSession:
    """curl_cffi.Session 的替代品：请求在 Roxy 页面内执行。"""

    def __init__(self, driver, base_url: str = MUSE_BASE, timeout: int = 60):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.adapter = BrowserDriverAdapter(driver, base_url=base_url, timeout=timeout)
        self.cookies = BrowserCookieJar(driver)

    # ---------- 核心请求 ----------

    def request(self, method: str, url: str, *, headers: dict | None = None, data=None, json_body=None) -> BrowserResponse:
        if not url.startswith("http://") and not url.startswith("https://"):
            url = self.base_url + "/" + url.lstrip("/")
        body: str | None = None
        hdrs = dict(headers or {})
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False, separators=(",", ":"))
            hdrs.setdefault("content-type", "application/json")
        elif data is not None:
            body = data if isinstance(data, str) else data.decode("utf-8", errors="replace")
        if method.upper() in ("GET", "HEAD"):
            body = None

        result = self.adapter.fetch(method, url, hdrs, body)
        self.cookies.refresh()
        return BrowserResponse(
            status_code=int(result.get("status") or 0),
            text=str(result.get("text") or ""),
            url=str(result.get("url") or url),
            headers=result.get("headers") or {},
        )

    def post(self, url, headers=None, data=None, json=None, **kwargs):
        return self.request("POST", url, headers=headers, data=data, json_body=json)

    def get(self, url, headers=None, **kwargs):
        return self.request("GET", url, headers=headers)

    # ---------- 兼容 curl_cffi.Session 的杂项 ----------

    def close(self) -> None:
        # 浏览器由 RoxySession 统一关闭，这里不退出驱动
        return None

    def refresh_cookies(self) -> None:
        self.cookies.refresh()

    def apply_snapshot(self, snapshot: dict | None) -> None:
        """把数据库快照中的 Cookie 写回浏览器并刷新本地 jar。"""
        snapshot = snapshot or {}
        cookies = snapshot.get("cookies") or []
        for c in cookies:
            if not isinstance(c, dict):
                continue
            name, value = c.get("name"), c.get("value")
            if not name or value is None:
                continue
            payload = {
                "name": str(name),
                "value": str(value),
                "path": c.get("path") or "/",
            }
            for key in ("domain", "secure", "httpOnly", "expiry", "sameSite"):
                if c.get(key) not in (None, ""):
                    payload[key] = c[key]
            try:
                self.adapter.driver.add_cookie(payload)
            except Exception:
                continue
        self.cookies.refresh()


def unix_now() -> int:
    return int(time.time())
