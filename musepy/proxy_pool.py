"""
高性价比住宅代理 Sticky Session 适配层

支持主流按量计费/不过期住宅代理服务商的一号一固定出口（Sticky Session）：
- IPRoyal（按量不过期，支持超长 Sticky Session）
- Decodo（原 Smartproxy，IP 纯净度与风控通过率均衡）
- DataImpulse（极限性价比，按量不过期）
- Oxylabs
- custom（自定义模板或静态代理 URL）
"""

from __future__ import annotations

import ipaddress
import json
import os
import secrets
import threading
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit

# 长 TTL 默认 30 天（43200 分钟）：一个账号的 Sticky Session 在整个使用周期内尽量不换出口 IP。
# 环境变量 PROXY_TTL_MINUTES 仍可覆盖。
DEFAULT_PROXY_TTL_MINUTES = 43200

# 出口 IP 探测 URL（依次尝试；第一个返回 JSON，第二个返回纯文本 IP）
DEFAULT_EXIT_IP_URLS: tuple[str, ...] = (
    "https://api.ipify.org?format=json",
    "https://ifconfig.me/ip",
)

PROVIDER_PRESETS: dict[str, str] = {
    "iproyal": "http://{username}:{password}_country-{country}_session-{session}_lifetime-{ttl}m@geo.iproyal.com:12321",
    "decodo": "http://user-{username}-country-{country}-session-{session}-sessionduration-{ttl}:{password}@gate.decodo.com:7000",
    "smartproxy": "http://user-{username}-country-{country}-session-{session}-sessionduration-{ttl}:{password}@gate.decodo.com:7000",
    "dataimpulse": "http://{username}__cr.{country};sessid.{session};sessttl.{ttl}:{password}@gw.dataimpulse.com:823",
    "oxylabs": "http://customer-{username}-cc-{country}-sessid-{session}-sesstime-{ttl}:{password}@pr.oxylabs.io:7777",
}

_PLACEHOLDER_PROXY = "http://user:pass@host:port"


@dataclass
class ProxyAllocation:
    """单个账号分配到的独立 Sticky 住宅代理信息"""

    url: str
    provider: str
    country: str
    session_id: str
    ttl_minutes: int
    server: str
    username: str
    password: str

    def masked_url(self) -> str:
        """隐藏密码用于日志输出"""
        if not self.url:
            return ""
        parsed = urlsplit(self.url)
        if not parsed.hostname:
            return self.url
        port_part = f":{parsed.port}" if parsed.port else ""
        if self.username or self.password:
            user_part = self.username or ""
            auth = f"{user_part}:***@" if self.password else f"{user_part}@"
        else:
            auth = ""
        return f"{parsed.scheme}://{auth}{parsed.hostname}{port_part}"

    def to_muse2api_proxy(self) -> dict[str, str]:
        """转为 muse2api AccountProxy 所需字典格式"""
        if not self.server:
            return {}
        return {
            "server": self.server,
            "username": self.username,
            "password": self.password,
        }


def _parse_proxy_parts(url: str) -> tuple[str, str, str]:
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if not parsed.scheme or not host:
        return "", "", ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = parsed.port or (1080 if parsed.scheme in ("socks5", "socks5h") else 80)
    server = f"{parsed.scheme}://{host}:{port}"
    username = unquote(parsed.username or "") if parsed.username is not None else ""
    password = unquote(parsed.password or "") if parsed.password is not None else ""
    return server, username, password


def proxy_to_url(proxy) -> str:
    """把 muse2api 风格 {server, username, password} 或代理 URL 转成带鉴权的代理 URL；空值返回 ""。"""
    if isinstance(proxy, str):
        return proxy.strip()
    if not isinstance(proxy, dict):
        return ""
    server = str(proxy.get("server") or "").strip()
    if not server:
        return ""
    username = str(proxy.get("username") or "")
    password = str(proxy.get("password") or "")
    if not username and not password:
        return server
    parsed = urlsplit(server)
    if not parsed.hostname:
        return ""
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port_part = f":{parsed.port}" if parsed.port else ""
    auth = f"{quote(username, safe='')}:{quote(password, safe='')}@"
    return f"{parsed.scheme}://{auth}{host}{port_part}"


def _extract_exit_ip(text: str) -> str:
    """从探测响应文本抽取并校验 IP：JSON {"ip": ...} 或纯文本首 token；非法返回 ""。"""
    raw = (text or "").strip()
    if not raw:
        return ""
    candidate = ""
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            data = None
        if isinstance(data, dict):
            candidate = str(data.get("ip") or "")
    else:
        parts = raw.split()
        candidate = parts[0] if parts else ""
    candidate = candidate.strip()
    if not candidate:
        return ""
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return ""


def probe_exit_ip(proxy, timeout: int = 15, urls: list[str] | tuple[str, ...] | None = None) -> str:
    """经指定代理探测出口 IP（必须走代理，禁止直连）。

    proxy 可为 {server, username, password} 或代理 URL；依次尝试 api.ipify.org / ifconfig.me，
    用 ipaddress 校验后返回规范 IP 字符串；全部失败返回 ""（不抛异常）。
    """
    proxy_url = proxy_to_url(proxy)
    if not proxy_url:
        return ""
    try:
        from curl_cffi import requests as cr
    except Exception:
        return ""
    proxies = {"http": proxy_url, "https": proxy_url}
    targets = [str(u).strip() for u in (urls if urls else DEFAULT_EXIT_IP_URLS) if str(u).strip()]
    for url in targets:
        try:
            r = cr.get(url, proxies=proxies, timeout=timeout)
        except Exception:
            continue
        if getattr(r, "status_code", 0) != 200:
            continue
        ip = _extract_exit_ip(getattr(r, "text", "") or "")
        if ip:
            return ip
    return ""


# 进程内已发出的 session_id 集合：保证同一进程里不同账号不复用同一个 Sticky Session。
_ISSUED_SESSION_IDS: set[str] = set()
_ISSUED_SESSION_LOCK = threading.Lock()


def reset_issued_sessions() -> None:
    """清空进程内已发 session_id 集合（仅供测试使用）。"""
    with _ISSUED_SESSION_LOCK:
        _ISSUED_SESSION_IDS.clear()


class StickyProxyProvider:
    """为每个账号生成独立 session_id 对应的固定住宅代理出口"""

    def __init__(
        self,
        provider: str = "custom",
        username: str = "",
        password: str = "",
        country: str = "jp",
        ttl_minutes: int = DEFAULT_PROXY_TTL_MINUTES,
        template: str = "",
        static_url: str = "",
    ):
        self.provider = (provider or "custom").strip().lower()
        self.username = (username or "").strip()
        self.password = password or ""
        self.country = (country or "jp").strip().lower()
        self.ttl_minutes = max(1, int(ttl_minutes or DEFAULT_PROXY_TTL_MINUTES))
        self.template = (template or "").strip()
        self.static_url = (static_url or "").strip()

    @classmethod
    def from_config(cls, cfg: dict | None) -> StickyProxyProvider | None:
        cfg = cfg or {}
        provider = (
            cfg.get("proxy_provider")
            or os.environ.get("PROXY_PROVIDER")
            or ""
        ).strip().lower()
        username = (
            cfg.get("proxy_username")
            or os.environ.get("PROXY_USERNAME")
            or ""
        ).strip()
        password = (
            cfg.get("proxy_password")
            or os.environ.get("PROXY_PASSWORD")
            or ""
        )
        country = (
            cfg.get("proxy_country")
            or os.environ.get("PROXY_COUNTRY")
            or "jp"
        ).strip().lower()
        ttl_raw = (
            cfg.get("proxy_ttl_minutes")
            or os.environ.get("PROXY_TTL_MINUTES")
            or DEFAULT_PROXY_TTL_MINUTES
        )
        ttl_minutes = max(1, int(ttl_raw))
        template = (
            cfg.get("proxy_template")
            or os.environ.get("PROXY_TEMPLATE")
            or ""
        ).strip()
        static_url = (
            cfg.get("proxy")
            or os.environ.get("PROXY")
            or ""
        ).strip()

        if static_url == _PLACEHOLDER_PROXY:
            static_url = ""

        has_preset = bool(provider and provider in PROVIDER_PRESETS and username and password)
        has_template = bool(template)
        has_static = bool(static_url)

        if not (has_preset or has_template or has_static):
            return None

        if not provider:
            provider = "custom"

        return cls(
            provider=provider,
            username=username,
            password=password,
            country=country,
            ttl_minutes=ttl_minutes,
            template=template,
            static_url=static_url,
        )

    @staticmethod
    def _new_session_id(avoid: set[str] | None = None) -> str:
        """生成进程内唯一（且不在 avoid 中）的 session_id：secrets.token_hex(6) 重试直到不重复。"""
        avoid_set = {str(x).strip() for x in (avoid or set()) if str(x).strip()}
        with _ISSUED_SESSION_LOCK:
            for _ in range(10000):
                sid = secrets.token_hex(6)
                if sid in _ISSUED_SESSION_IDS or sid in avoid_set:
                    continue
                _ISSUED_SESSION_IDS.add(sid)
                return sid
        raise RuntimeError("无法生成唯一的代理 session_id（重试 10000 次仍冲突）")

    def allocate(
        self,
        session_id: str | None = None,
        country: str | None = None,
        ttl_minutes: int | None = None,
        avoid: set[str] | None = None,
    ) -> ProxyAllocation:
        explicit = (session_id or "").strip()
        if explicit:
            sid = explicit
            with _ISSUED_SESSION_LOCK:
                _ISSUED_SESSION_IDS.add(sid)
        else:
            sid = self._new_session_id(avoid)
        cc = (country or self.country or "jp").strip().lower()
        ttl = max(1, int(ttl_minutes if ttl_minutes is not None else self.ttl_minutes))

        tpl = self.template or PROVIDER_PRESETS.get(self.provider, "")
        if tpl:
            safe_user = quote(self.username, safe="-_.")
            safe_pass = quote(self.password, safe="-_.")
            safe_cc = quote(cc, safe="-_.")
            safe_sid = quote(sid, safe="-_.")
            rendered = tpl.format(
                username=safe_user,
                password=safe_pass,
                country=safe_cc,
                session=safe_sid,
                ttl=ttl,
            )
            used_provider = self.provider if self.provider in PROVIDER_PRESETS else "custom"
        elif self.static_url:
            if "{session}" in self.static_url or "{country}" in self.static_url:
                rendered = self.static_url.format(
                    username=quote(self.username, safe="-_."),
                    password=quote(self.password, safe="-_."),
                    country=quote(cc, safe="-_."),
                    session=quote(sid, safe="-_."),
                    ttl=ttl,
                )
            else:
                rendered = self.static_url
            used_provider = self.provider or "custom"
        else:
            raise ValueError(f"未配置有效的代理模板或静态代理 URL (provider={self.provider})")

        server, parsed_user, parsed_pass = _parse_proxy_parts(rendered)
        return ProxyAllocation(
            url=rendered,
            provider=used_provider,
            country=cc,
            session_id=sid,
            ttl_minutes=ttl,
            server=server,
            username=parsed_user,
            password=parsed_pass,
        )
