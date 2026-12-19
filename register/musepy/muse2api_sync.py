"""
muse2api 账号同步客户端（契约 v2）

注册完成后把账号 Cookie、过期时间、Sticky 代理、注册时间戳、邀请码与契约 v2 扩展字段
（contract_version / profile_id / exit_ip / proxy_country / proxy_session_id / fingerprint）
推送到 muse2api（POST /admin/accounts）。

- 能力协商：首次同步前 GET /admin/meta（缓存在实例上，timeout 10s）。旧服务端
  （404 / 超时 / 非 200）视为 v1：只发 v1 字段、不传 contract_version 等 extras。
- 幂等：profile_id 非空时服务端按幂等键复用既有账号（返回同一 id 且 deduped=true）。
- 邀请码：调用方 fill_invite 默认 False；仅当fill_invite=True 且服务端声明
  capabilities.invite_sync=true（或旧服务端无 meta）时才调 POST /admin/accounts/{aid}/invite-sync；
  meta 存在且 invite_sync=false → 不调用，返回 invite=None, invite_error=None, invite_skipped=True。
- 重试：传输异常/超时/5xx/409/429/200 非 JSON 视为可重试，重试 3 次
  （退避 0.5s / 2s / 5s + 小抖动）；400/401/403/422 不重试（文案带状态码与响应摘要，不含密钥）。
- 保活：客户端导入时不调用 keepalive（trigger_keepalive 默认 False）；服务端后台保活循环会
  自动接管（导入后约 ≤60s 被唤醒，最迟 1 个保活周期，默认 900s）。
"""

from __future__ import annotations

import random
import time
from typing import Any

from curl_cffi import requests as cr

DEFAULT_RETRY_DELAYS: tuple[float, ...] = (0.5, 2.0, 5.0)
META_TIMEOUT = 10.0
_JITTER_MAX = 0.15
_RETRYABLE_STATUSES = {409, 429}


def _status_retryable(status_code: int) -> bool:
    """5xx、409（忙 / ip_conflict）、429 可重试；其余 4xx 不重试。"""
    return status_code >= 500 or status_code in _RETRYABLE_STATUSES


def _clean_fingerprint(fingerprint: dict | None) -> dict:
    """只保留非空字段（与 muse2api build_emulation_commands 的入参形状一致）。"""
    if not isinstance(fingerprint, dict):
        return {}
    out: dict = {}
    for key in ("os", "platform", "ua", "lang", "locale", "timezone", "tz"):
        val = fingerprint.get(key)
        if isinstance(val, str) and val.strip():
            out[key] = val.strip()
    vp = fingerprint.get("viewport")
    if isinstance(vp, dict):
        vp_out: dict[str, int] = {}
        for dim in ("width", "height"):
            try:
                n = int(vp.get(dim))
            except (TypeError, ValueError):
                continue
            if n > 0:
                vp_out[dim] = n
        if vp_out:
            out["viewport"] = vp_out
    return out


class Muse2ApiSyncError(RuntimeError):
    """muse2api 同步失败；retryable 表示调用方可以退避重试。"""

    def __init__(self, message: str, status_code: int | None = None, body: str = "",
                 retryable: bool = False):
        super().__init__(message)
        self.status_code = status_code
        self.body = body
        self.retryable = bool(retryable)


class Muse2ApiSync:
    def __init__(self, base_url: str, api_key: str = "", timeout: int = 30,
                 retry_delays: tuple[float, ...] | list[float] | None = None):
        self.base = (base_url or "").strip().rstrip("/")
        if not self.base:
            raise ValueError("muse2api base_url 不能为空")
        self.api_key = (api_key or "").strip()
        self.timeout = timeout
        self.retry_delays = tuple(
            float(x) for x in (retry_delays if retry_delays is not None else DEFAULT_RETRY_DELAYS)
        )
        self.s = cr.Session(timeout=timeout)
        self.meta: dict | None = None
        self._meta_checked = False

    def close(self) -> None:
        try:
            self.s.close()
        except Exception:
            pass

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    # ---------- 能力协商 ----------

    def get_meta(self, force: bool = False) -> dict | None:
        """GET /admin/meta（缓存到实例）；失败/超时/404/非 200 → None（视为旧服务端 v1）。"""
        if self._meta_checked and not force:
            return self.meta
        self._meta_checked = True
        self.meta = None
        try:
            r = self.s.get(f"{self.base}/admin/meta", headers=self._headers(), timeout=META_TIMEOUT)
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict):
                    self.meta = data
        except Exception:
            self.meta = None
        return self.meta

    @staticmethod
    def _capabilities(meta: dict | None) -> dict:
        if not isinstance(meta, dict):
            return {}
        caps = meta.get("capabilities")
        return caps if isinstance(caps, dict) else {}

    @classmethod
    def _supports_account_extras(cls, meta: dict | None) -> bool:
        if not isinstance(meta, dict):
            return False
        if cls._capabilities(meta).get("account_extras") is True:
            return True
        try:
            return int(meta.get("contract_version") or 0) >= 2
        except (TypeError, ValueError):
            return False

    @classmethod
    def _supports_invite_sync(cls, meta: dict | None) -> bool:
        # 旧服务端（meta 不存在）：保留旧行为——调用 invite-sync 并容忍 404
        if meta is None:
            return True
        return cls._capabilities(meta).get("invite_sync") is True

    # ---------- HTTP ----------

    def _format_error(self, method: str, path: str, status: int, text: str) -> str:
        summary = " ".join((text or "").split())[:200]
        raw = text or ""
        hint = ""
        if status == 401:
            hint = "（muse2api_key 错误或缺失）"
        elif status == 403:
            hint = "（无权限或请求被拒绝）"
        elif status == 400 and "proxy_required" in raw:
            hint = "（服务端强制代理模式，缺少有效 proxy）"
        elif status == 409 and "ip_conflict" in raw:
            hint = "（exit_ip / proxy_session_id 冲突，需人工处理）"
        elif status == 409 and "正在执行任务或检测" in raw:
            hint = "（账号正忙，可稍后重试）"
        elif status == 422:
            hint = "（字段不合法）"
        return f"{method} {path} {status}{hint}: {summary}"

    def _raw_request(self, method: str, path: str, json_body: dict | None = None,
                     timeout: float | None = None) -> tuple[int, str, Any]:
        """单次请求，不重试。传输异常/超时统一转为可重试的 Muse2ApiSyncError。"""
        url = f"{self.base}{path}"
        t = self.timeout if timeout is None else timeout
        kwargs: dict = {"headers": self._headers(), "timeout": t}
        if json_body is not None:
            kwargs["json"] = json_body
        try:
            if method == "GET":
                r = self.s.get(url, **kwargs)
            else:
                r = self.s.post(url, **kwargs)
        except Exception as e:  # curl_cffi 连接 / 超时 / DNS 等
            raise Muse2ApiSyncError(
                f"{method} {path} 请求异常: {type(e).__name__}: {str(e)[:200]}",
                retryable=True,
            ) from e
        text = r.text or ""
        try:
            data = r.json()
        except Exception:
            data = None
        return r.status_code, text, data

    def _request_json(self, method: str, path: str, json_body: dict | None = None,
                      timeout: float | None = None,
                      retry_delays: tuple[float, ...] | None = None) -> tuple[int, Any]:
        """带重试的 JSON 请求，返回 (status_code, dict)；最终失败抛 Muse2ApiSyncError。

        可重试：传输异常、5xx、409、429、200 非 JSON（或非 JSON 对象）；
        不可重试：400/401/403/422 等其它 4xx。
        """
        delays = tuple(self.retry_delays if retry_delays is None else retry_delays)
        attempt = 0
        while True:
            try:
                status, text, data = self._raw_request(method, path, json_body, timeout)
                if status >= 400:
                    raise Muse2ApiSyncError(
                        self._format_error(method, path, status, text),
                        status_code=status, body=text,
                        retryable=_status_retryable(status),
                    )
                if not isinstance(data, dict):
                    raise Muse2ApiSyncError(
                        f"{method} {path} 返回非 JSON 对象 (HTTP {status}): "
                        f"{' '.join(text.split())[:160]}",
                        status_code=status, body=text, retryable=True,
                    )
                return status, data
            except Muse2ApiSyncError as e:
                if not e.retryable or attempt >= len(delays):
                    raise
                delay = max(0.0, delays[attempt])
                attempt += 1
                time.sleep(delay + random.uniform(0.0, _JITTER_MAX))

    # ---------- 同步 ----------

    def sync_account(
        self,
        label: str,
        cookies: dict[str, str],
        cookies_exp: dict[str, int] | None = None,
        proxy: dict[str, str] | None = None,
        registered_at: int | None = None,
        own_invite_code: str = "",
        profile_id: str = "",
        trigger_keepalive: bool = False,
        fill_invite: bool = False,
        invite_max_count: int | None = None,
        exit_ip: str = "",
        proxy_country: str = "",
        proxy_session_id: str = "",
        fingerprint: dict | None = None,
    ) -> dict:
        """导入账号到 muse2api（契约 v2；profile_id 命中时服务端幂等复用既有账号）。

        - 客户端导入时不调用 keepalive（除非显式 trigger_keepalive=True）；服务端后台保活循环自动接管。
        - 邀请码仅在 fill_invite=True 且服务端支持 invite_sync（或旧服务端）时同步。
        - 可重试错误重试 3 次（0.5s / 2s / 5s + 抖动），最终失败抛 Muse2ApiSyncError。
        """
        expires: dict[str, int] = {}
        for k, v in (cookies_exp or {}).items():
            if not v:
                continue
            try:
                expires[k] = int(v)
            except (TypeError, ValueError):
                continue  # 个别非法过期时间跳过该条，不让整次同步失败

        meta = self.get_meta()
        caps = self._capabilities(meta)
        supports_extras = self._supports_account_extras(meta)

        payload: dict = {
            "label": label,
            "cookies": dict(cookies or {}),
            "expires": expires,
        }
        if proxy and proxy.get("server"):
            payload["proxy"] = proxy
        if registered_at:
            payload["registered_at"] = int(registered_at)
        if own_invite_code:
            payload["own_invite_code"] = own_invite_code
        if profile_id:
            payload["profile_id"] = profile_id
        if invite_max_count:
            payload["invite_max_count"] = int(invite_max_count)

        if supports_extras:
            payload["contract_version"] = 2
            if str(exit_ip or "").strip():
                payload["exit_ip"] = str(exit_ip).strip()
            if str(proxy_country or "").strip():
                payload["proxy_country"] = str(proxy_country).strip()
            if str(proxy_session_id or "").strip():
                payload["proxy_session_id"] = str(proxy_session_id).strip()
            fp = _clean_fingerprint(fingerprint)
            if fp:
                payload["fingerprint"] = fp

        if meta is not None and caps.get("require_proxy") is True and not payload.get("proxy"):
            print(
                "[muse2api] 警告: 服务端 capabilities.require_proxy=true（强制代理模式），"
                "但本次同步未携带 proxy，POST /admin/accounts 大概率返回 400 proxy_required",
                flush=True,
            )

        _, add_resp = self._request_json("POST", "/admin/accounts", payload)
        added = add_resp.get("added") or []
        if not added or not added[0].get("id"):
            raise Muse2ApiSyncError(f"muse2api 未返回有效 account_id: {str(add_resp)[:200]}")
        aid = added[0]["id"]
        deduped = bool(add_resp.get("deduped") or added[0].get("deduped"))

        ka_resp = None
        keepalive_error = None
        if trigger_keepalive:
            try:
                _, ka_resp = self._request_json(
                    "POST", f"/admin/accounts/{aid}/keepalive", retry_delays=(),
                )
            except Muse2ApiSyncError as e:
                keepalive_error = str(e)
            except Exception as e:  # noqa: BLE001
                keepalive_error = str(e)

        invite_resp = None
        invite_error = None
        invite_skipped = False
        invite_skipped_reason = ""
        if not fill_invite:
            invite_skipped = True
            invite_skipped_reason = "disabled"
        elif not self._supports_invite_sync(meta):
            invite_skipped = True
            invite_skipped_reason = "unsupported"
        else:
            try:
                st, text, data = self._raw_request(
                    "POST", f"/admin/accounts/{aid}/invite-sync", timeout=180,
                )
                if st == 404:
                    invite_resp = None  # 旧版 muse2api 没有该接口
                elif st >= 400:
                    invite_error = f"HTTP {st}: {' '.join(text.split())[:160]}"
                else:
                    invite_resp = data if isinstance(data, dict) else {}
            except Exception as e:  # noqa: BLE001
                invite_error = str(e)

        return {
            "account_id": aid,
            "added": add_resp,
            "deduped": deduped,
            "keepalive": ka_resp,
            "keepalive_error": keepalive_error,
            "invite": invite_resp,
            "invite_error": invite_error,
            "invite_skipped": invite_skipped,
            "invite_skipped_reason": invite_skipped_reason,
            "meta": meta,
        }
