"""
RoxyBrowser 本地 HTTP API 客户端

只负责环境管理：探测工作区、创建/打开/关闭/删除 Roxy Profile。
注册协议本身不经过 DOM 操作，而是在打开后的浏览器页面内用 fetch 发起。

支持环境变量覆盖：ROXY_API_BASE / ROXY_API_TOKEN / ROXY_WORKSPACE_ID / ROXY_PROJECT_ID。
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from urllib import error as _urlerror
from urllib import parse as _urlparse
from urllib import request as _urlrequest
from urllib.parse import unquote, urlparse


class RoxyError(RuntimeError):
    """Roxy API 调用失败"""


# 低流量 Chrome 启动参数：关闭图片、远程字体、后台联网、组件更新/同步、遥测等，
# 只保留页面内 fetch 所需的网络请求。可通过 roxy_low_traffic=false 关闭。
LOW_TRAFFIC_ARGS: tuple[str, ...] = (
    "--blink-settings=imagesEnabled=false",
    "--disable-remote-fonts",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-sync",
    "--disable-default-apps",
    "--disable-domain-reliability",
    "--no-pings",
    "--metrics-recording-only",
    "--disable-breakpad",
    "--disable-crash-reporter",
    "--disable-client-side-phishing-detection",
    "--safebrowsing-disable-auto-update",
    "--disable-features=Translate,MediaRouter,OptimizationHints,InterestFeedContentSuggestions,"
    "AutofillServerCommunication,NetworkTimeServiceQuerying,CalculateNativeWinOcclusion",
)


@dataclass
class RoxyConfig:
    api_base: str = "http://127.0.0.1:50100"
    mode: str = "official"  # official=官方 API(50100)；local=roxy-unlimited-windows 本地 API(50001)
    locale: str = ""
    api_token: str = ""
    workspace_id: str = ""
    project_id: str = ""
    create_path: str = "/browser/create"
    open_path: str = "/browser/open"
    close_path: str = "/browser/close"
    delete_path: str = "/browser/delete"
    workspace_path: str = "/browser/workspace"
    open_headless: bool = False
    api_timeout: int = 90
    api_retries: int = 3
    api_retry_delay: float = 2.0
    create_interval: float = 1.5
    proxy_check_channel: str = "IPRust.io"
    random_os: bool = True
    os_choices: tuple[str, ...] = ("Windows", "macOS")
    default_os: str = "macOS"
    default_os_version: str = ""
    open_extra_params: dict = field(default_factory=dict)
    low_traffic: bool = True

    @classmethod
    def from_config(cls, cfg: dict | None) -> RoxyConfig:
        cfg = cfg or {}

        def pick(key: str, env: str, default=""):
            value = cfg.get(key)
            if value is None or value == "":
                value = os.environ.get(env, "")
            return default if value == "" else value

        def pick_bool(key: str, env: str, default: bool = False) -> bool:
            value = pick(key, env, "")
            if value == "":
                return default
            if isinstance(value, str):
                return value.strip().lower() not in ("0", "false", "no", "off")
            return bool(value)

        choices_raw = str(pick("roxy_os_choices", "ROXY_OS_CHOICES", "Windows,macOS"))
        choices = tuple(x.strip() for x in choices_raw.split(",") if x.strip()) or ("Windows", "macOS")
        mode = str(pick("roxy_mode", "ROXY_MODE", "official")).strip().lower()
        if mode not in ("official", "local"):
            mode = "official"
        return cls(
            api_base=str(pick("roxy_api_base", "ROXY_API_BASE", "http://127.0.0.1:50100")).strip().rstrip("/"),
            mode=mode,
            locale=str(pick("roxy_locale", "ROXY_LOCALE", "")).strip(),
            api_token=str(pick("roxy_api_token", "ROXY_API_TOKEN", "")).strip(),
            workspace_id=str(pick("roxy_workspace_id", "ROXY_WORKSPACE_ID", "")).strip(),
            project_id=str(pick("roxy_project_id", "ROXY_PROJECT_ID", "")).strip(),
            create_path=str(pick("roxy_create_path", "ROXY_CREATE_PATH", "/browser/create")).strip(),
            open_path=str(pick("roxy_open_path", "ROXY_OPEN_PATH", "/browser/open")).strip(),
            close_path=str(pick("roxy_close_path", "ROXY_CLOSE_PATH", "/browser/close")).strip(),
            delete_path=str(pick("roxy_delete_path", "ROXY_DELETE_PATH", "/browser/delete")).strip(),
            workspace_path=str(pick("roxy_workspace_path", "ROXY_WORKSPACE_PATH", "/browser/workspace")).strip(),
            open_headless=pick_bool("roxy_open_headless", "ROXY_OPEN_HEADLESS", False),
            api_timeout=int(pick("roxy_api_timeout", "ROXY_API_TIMEOUT", 90)),
            api_retries=max(1, int(pick("roxy_api_retries", "ROXY_API_RETRIES", 3))),
            api_retry_delay=max(0.1, float(pick("roxy_api_retry_delay", "ROXY_API_RETRY_DELAY", 2.0))),
            create_interval=max(0.0, float(pick("roxy_create_interval", "ROXY_CREATE_INTERVAL", 1.5))),
            proxy_check_channel=str(pick("roxy_proxy_check_channel", "ROXY_PROXY_CHECK_CHANNEL", "IPRust.io")).strip(),
            random_os=pick_bool("roxy_random_os_on_create", "ROXY_RANDOM_OS_ON_CREATE", True),
            os_choices=choices,
            default_os=str(pick("roxy_default_os", "ROXY_DEFAULT_OS", "macOS")).strip() or "macOS",
            default_os_version=str(pick("roxy_default_os_version", "ROXY_DEFAULT_OS_VERSION", "")).strip(),
            open_extra_params=dict(cfg.get("roxy_open_extra_params") or {}),
            low_traffic=pick_bool("roxy_low_traffic", "ROXY_LOW_TRAFFIC", True),
        )


@dataclass
class RoxyOpenResult:
    profile_id: str
    raw: dict
    debugger_address: str = ""
    webdriver_url: str = ""
    ws_endpoint: str = ""

    @property
    def has_driver_target(self) -> bool:
        return bool(self.webdriver_url or self.debugger_address or self.ws_endpoint)


def proxy_url_to_roxy_info(proxy_url: str, check_channel: str = "") -> dict:
    """把代理 URL 转成 Roxy /browser/create 的 proxyInfo。"""
    text = (proxy_url or "").strip()
    if not text:
        raise ValueError("代理为空")
    parsed = urlparse(text)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https", "socks5", "socks5h"):
        raise ValueError(f"Roxy 不支持该代理协议: {scheme or '-'}")
    if not parsed.hostname or not parsed.port:
        raise ValueError("代理格式缺少 host/port")
    protocol = {"http": "HTTP", "https": "HTTPS", "socks5": "SOCKS5", "socks5h": "SOCKS5"}[scheme]
    info = {
        "moduleId": 0,
        "proxyMethod": "custom",
        "proxyCategory": protocol,
        "ipType": "IPV4",
        "protocol": protocol,
        "host": parsed.hostname,
        "port": str(parsed.port),
    }
    if parsed.username:
        info["proxyUserName"] = unquote(parsed.username)
    if parsed.password:
        info["proxyPassword"] = unquote(parsed.password)
    if check_channel:
        info["checkChannel"] = check_channel
    return info


def roxy_info_to_proxy_url(info: dict | None) -> str:
    """把 proxyInfo 转回 `protocol://user:pass@host:port` 形式（本地 API 用）。"""
    if not isinstance(info, dict) or not info:
        return ""
    host = str(info.get("host") or "").strip()
    port = str(info.get("port") or "").strip()
    if not host or not port:
        return ""
    proto = str(info.get("protocol") or info.get("proxyCategory") or "HTTP").strip().lower()
    if proto == "socks5":
        proto = "socks5h"
    user = str(info.get("proxyUserName") or info.get("username") or "")
    pwd = str(info.get("proxyPassword") or info.get("password") or "")
    auth = ""
    if user or pwd:
        auth = f"{_urlparse.quote(user, safe='')}:{_urlparse.quote(pwd, safe='')}@"
    return f"{proto}://{auth}{host}:{port}"


def _normalize_local_os(os_name: str) -> str:
    """本地 API 只支持 Windows 10 / Windows 11。"""
    text = str(os_name or "").strip()
    low = text.lower()
    if low in ("macos", "darwin", "linux", "mac"):
        return "Windows 11"
    if "10" in text:
        return "Windows 10"
    if "11" in text or not text:
        return "Windows 11"
    return "Windows 11"


def _dig(payload, *keys):
    cur = payload
    for key in keys:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return cur


def _first(payload: dict, paths: list[tuple[str, ...]]) -> str:
    for path in paths:
        value = _dig(payload, *path)
        if value not in (None, ""):
            return str(value).strip()
    return ""


def _extract_workspace_items(payload: dict) -> list[dict]:
    out: list[dict] = []
    data = payload.get("data") if isinstance(payload, dict) else None
    rows = None
    if isinstance(data, dict):
        rows = data.get("rows") or data.get("list") or data.get("records")
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            wid = row.get("id") or row.get("workspaceId") or row.get("workspace_id")
            wname = row.get("workspaceName") or row.get("workspace_name") or row.get("name") or str(wid or "")
            projects = row.get("project_details") or row.get("projectDetails") or row.get("projects") or []
            if not wid:
                continue
            if isinstance(projects, list) and projects:
                for proj in projects:
                    if not isinstance(proj, dict):
                        continue
                    pid = proj.get("projectId") or proj.get("project_id") or proj.get("id") or ""
                    if pid:
                        out.append({
                            "id": str(wid),
                            "name": str(wname),
                            "projectId": str(pid),
                            "projectName": str(proj.get("projectName") or proj.get("project_name") or pid),
                        })
            else:
                out.append({"id": str(wid), "name": str(wname), "projectId": "", "projectName": ""})
    if out:
        return out

    def walk(node):
        if isinstance(node, dict):
            wid = _first(node, [("workspaceId",), ("workspace_id",), ("teamId",), ("team_id",), ("companyId",), ("orgId",)])
            if wid:
                out.append({
                    "id": wid,
                    "name": node.get("workspaceName") or node.get("teamName") or node.get("name") or wid,
                    "projectId": str(node.get("projectId") or node.get("project_id") or ""),
                    "projectName": str(node.get("projectName") or node.get("project_name") or ""),
                })
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    return out


class RoxyBrowserClient:
    """Roxy 本地 API 客户端，线程安全调用 create。"""

    _create_lock = threading.Lock()
    _last_create_at = 0.0

    def __init__(self, config: RoxyConfig | None = None):
        self.cfg = config or RoxyConfig()
        self.cfg.api_base = self.cfg.api_base.rstrip("/")

    @classmethod
    def from_config(cls, cfg: dict | None = None) -> RoxyBrowserClient:
        return cls(RoxyConfig.from_config(cfg))

    # ---------- 基础请求 ----------

    def _join(self, base: str, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return base.rstrip("/") + "/" + path.lstrip("/")

    def _raw_request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
    ) -> dict:
        url = self._join(self.cfg.api_base, path)
        if params:
            query = _urlparse.urlencode({k: v for k, v in params.items() if v is not None})
            if query:
                url = f"{url}?{query}"
        data = None
        headers = {"Accept": "application/json"}
        if json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.cfg.api_token:
            # 官方要求请求头带 token，同时兼容 Authorization
            headers["token"] = self.cfg.api_token
            headers["Authorization"] = f"Bearer {self.cfg.api_token}"

        req = _urlrequest.Request(url, data=data, headers=headers, method=method.upper())
        opener = _urlrequest.build_opener(_urlrequest.ProxyHandler({}))
        try:
            with opener.open(req, timeout=self.cfg.api_timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                status = getattr(resp, "status", 200)
        except _urlerror.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            raise RoxyError(f"Roxy API 请求失败 {method.upper()} {path} HTTP {e.code}: {body[:300]}") from e
        except Exception as e:
            raise RoxyError(f"Roxy API 请求失败 {method.upper()} {path}: {e}") from e

        if not (200 <= status < 300):
            raise RoxyError(f"Roxy API 请求失败 {method.upper()} {path} HTTP {status}: {raw[:300]}")
        try:
            payload = json.loads(raw) if raw else {}
        except Exception:
            payload = {"raw": raw}
        if isinstance(payload, dict):
            code = payload.get("code")
            ok = payload.get("ok")
            success = payload.get("success")
            if code not in (None, 0, 200, "0", "200") and ok is not True and success is not True:
                msg = payload.get("msg") or payload.get("message") or payload.get("error") or raw[:300]
                raise RoxyError(f"Roxy API 返回失败 {method.upper()} {path}: {msg}")
            return payload
        return {"data": payload}

    @staticmethod
    def _is_retryable(exc: Exception) -> bool:
        text = str(exc or "").lower()
        return any(k in text for k in ("timeout", "timed out", "connection", "temporarily",
                                       "http 500", "http 502", "http 503", "http 504", "http 429"))

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
        retries: int | None = None,
    ) -> dict:
        attempts = max(1, int(retries if retries is not None else self.cfg.api_retries))
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                return self._raw_request(method, path, params=params, json_body=json_body)
            except RoxyError as exc:
                last_exc = exc
                if attempt >= attempts or not self._is_retryable(exc):
                    raise
                time.sleep(self.cfg.api_retry_delay * attempt)
        raise last_exc or RoxyError(f"Roxy API 请求失败 {method} {path}")

    # ---------- 工作区 ----------

    def list_workspaces(self) -> dict:
        payload = self.request("GET", self.cfg.workspace_path, retries=1)
        items = _extract_workspace_items(payload)
        return {"ok": bool(items), "items": items, "raw": payload}

    def resolve_ids(self) -> tuple[str, str]:
        """返回 (workspaceId, projectId)，配置为空时自动从 /browser/workspace 解析。"""
        if self.cfg.mode == "local":
            # roxy-unlimited-windows 本地 API 不需要工作区 / token
            return "local", ""
        wid = (self.cfg.workspace_id or "").strip()
        pid = (self.cfg.project_id or "").strip()
        if wid and pid:
            return wid, pid
        if not wid:
            try:
                result = self.list_workspaces()
            except RoxyError:
                result = {"ok": False, "items": []}
            items = result.get("items") or []
            if items:
                wid = items[0]["id"]
                if not pid:
                    pid = items[0].get("projectId") or ""
        if not wid:
            raise RoxyError(
                "缺少 roxy_workspace_id：请在 config.json 填写 roxy_workspace_id，"
                "或确认 Roxy 客户端已启动且 roxy_api_base/token 正确"
            )
        self.cfg.workspace_id = wid
        if pid:
            self.cfg.project_id = pid
        return wid, pid

    def workspace_id(self) -> str:
        return self.resolve_ids()[0]

    # ---------- 环境管理 ----------

    def pick_os(self) -> str:
        if self.cfg.mode == "local":
            return secrets.choice(("Windows 11", "Windows 10"))
        if self.cfg.random_os and self.cfg.os_choices:
            return secrets.choice(list(self.cfg.os_choices))
        return self.cfg.default_os or "macOS"

    @staticmethod
    def random_profile_name(prefix: str = "muse") -> str:
        return f"{prefix}-{secrets.token_hex(4)}"

    def create_profile(
        self,
        *,
        name: str = "",
        os_name: str = "",
        os_version: str = "",
        proxy_info: dict | None = None,
        proxy_url: str = "",
        extra: dict | None = None,
    ) -> str:
        wid, pid = self.resolve_ids()
        if self.cfg.mode == "local":
            body: dict = {
                "windowName": name or self.random_profile_name(),
                "os": _normalize_local_os(os_name or self.pick_os()),
                "proxy": (proxy_url or roxy_info_to_proxy_url(proxy_info) or "direct"),
                "open": False,
            }
            if self.cfg.locale:
                body["locale"] = self.cfg.locale
        else:
            body = {
                "workspaceId": wid,
                "name": name or self.random_profile_name(),
                "os": os_name or self.pick_os(),
            }
            if pid:
                body["projectId"] = pid
            version = os_version or self.cfg.default_os_version
            if version and not self.cfg.random_os:
                body["osVersion"] = version
            if proxy_info:
                body["proxyInfo"] = proxy_info
        if extra:
            body.update(extra)

        last_msg = ""
        for attempt in range(6):
            with self._create_lock:
                # 同一 workspace 串行创建，并错开请求间隔
                wait_for = self.cfg.create_interval - (time.time() - RoxyBrowserClient._last_create_at)
                if wait_for > 0 and RoxyBrowserClient._last_create_at > 0:
                    time.sleep(wait_for)
                try:
                    result = self.request(
                        "POST",
                        self.cfg.create_path,
                        json_body=body,
                        retries=1,
                    )
                except RoxyError as exc:
                    last_msg = str(exc)
                    if ("正在创建中" in last_msg or "创建中" in last_msg) and attempt < 5:
                        time.sleep(min(8.0, 1.5 * (2 ** attempt)))
                        continue
                    raise
                finally:
                    RoxyBrowserClient._last_create_at = time.time()
            profile_id = _first(result, [
                ("id",), ("dirId",), ("dir_id",), ("profile_id",), ("profileId",),
                ("data", "id"), ("data", "dirId"), ("data", "dir_id"),
                ("data", "profile_id"), ("data", "profileId"),
            ])
            if not profile_id:
                raise RoxyError(f"Roxy 创建环境成功但未返回 dirId/profileId: {result}")
            return profile_id
        raise RoxyError(f"Roxy 创建环境重试多次仍失败: {last_msg}")

    def open_profile(self, profile_id: str, *, headless: bool | None = None) -> RoxyOpenResult:
        """打开指定 Roxy 环境，返回 Selenium 挂接所需信息。"""
        if not profile_id:
            raise RoxyError("profile_id 不能为空")
        headless_flag = bool(self.cfg.open_headless if headless is None else headless)
        if self.cfg.mode == "local":
            params = dict(self.cfg.open_extra_params or {})
            if self.cfg.low_traffic:
                args = list(params.get("args") or [])
                for flag in LOW_TRAFFIC_ARGS:
                    if flag not in args:
                        args.append(flag)
                params["args"] = args
                params.setdefault("startUrl", "about:blank")
            params.setdefault("dirId", profile_id)
            params["headless"] = headless_flag
        else:
            wid, _ = self.resolve_ids()
            params = dict(self.cfg.open_extra_params or {})
            params.setdefault("workspaceId", wid)
            params.setdefault("dirId", int(profile_id) if str(profile_id).isdigit() else profile_id)
            if not isinstance(params.get("args"), list):
                params["args"] = []
            if self.cfg.low_traffic:
                args = list(params.get("args") or [])
                for flag in LOW_TRAFFIC_ARGS:
                    if flag not in args:
                        args.append(flag)
                params["args"] = args
            params.setdefault("forceOpen", True)
            params["headless"] = headless_flag

        path = self.cfg.open_path.format(profile_id=profile_id)
        result = self.request("POST", path, json_body=params, retries=1 if self.cfg.mode == "local" else None)
        debugger_address = _first(result, [
            ("debuggerAddress",), ("debugger_address",), ("debugger",), ("http",),
            ("data", "debuggerAddress"), ("data", "debugger_address"), ("data", "debugger"), ("data", "http"),
        ])
        webdriver_url = _first(result, [
            ("webdriver",), ("webDriver",), ("webdriver_url",), ("webdriverUrl",),
            ("selenium",), ("selenium_url",), ("seleniumUrl",),
            ("data", "webdriver"), ("data", "webDriver"), ("data", "webdriver_url"), ("data", "webdriverUrl"),
            ("data", "selenium"), ("data", "selenium_url"), ("data", "seleniumUrl"),
        ])
        ws_endpoint = _first(result, [
            ("ws",), ("wsEndpoint",), ("ws_endpoint",), ("debuggerWsUrl",),
            ("data", "ws"), ("data", "wsEndpoint"), ("data", "ws_endpoint"), ("data", "debuggerWsUrl"),
        ])
        opened = RoxyOpenResult(
            profile_id=str(profile_id),
            raw=result,
            debugger_address=debugger_address,
            webdriver_url=webdriver_url,
            ws_endpoint=ws_endpoint,
        )
        if not opened.has_driver_target:
            raise RoxyError(
                "Roxy 已打开环境但未返回 webdriver/debuggerAddress，"
                f"请检查 roxy_open_path 或接口响应: {json.dumps(result, ensure_ascii=False)[:400]}"
            )
        return opened

    def close_profile(self, profile_id: str) -> None:
        if not profile_id:
            return
        if self.cfg.mode == "local":
            body = {"dirId": profile_id}
        else:
            wid, _ = self.resolve_ids()
            body = {
                "workspaceId": wid,
                "dirId": int(profile_id) if str(profile_id).isdigit() else profile_id,
            }
        path = self.cfg.close_path.format(profile_id=profile_id)
        self.request("POST", path, json_body=body, retries=1 if self.cfg.mode == "local" else None)

    def delete_profile(self, profile_id: str) -> None:
        if not profile_id:
            return
        if self.cfg.mode == "local":
            body = {"dirId": profile_id}
        else:
            wid, _ = self.resolve_ids()
            body = {
                "workspaceId": wid,
                "dirIds": [int(profile_id) if str(profile_id).isdigit() else profile_id],
            }
        path = self.cfg.delete_path.format(profile_id=profile_id)
        self.request("POST", path, json_body=body, retries=1 if self.cfg.mode == "local" else None)
