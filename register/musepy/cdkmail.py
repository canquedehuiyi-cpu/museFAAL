"""
cdk.veilimage.com 邮箱提取 API 封装

文档: https://cdk.veilimage.com/api-docs
POST /api/v1/open/claim?format=json 用身份密钥（X-API-Identity: IDK-...）
按 category 从账户余额提取邮箱，返回 email + receive_api（以及 split_email / split_api）；
支持 request_id 幂等提取与 GET /api/v1/open/claim-result 超时对账。

纯 HTTP，不依赖浏览器。
"""

import time

from curl_cffi import requests as cr

from .tempmail import extract_otp

BASE = "https://cdk.veilimage.com"

CATEGORIES = ("fast_food", "mixed", "premium", "custom")


class CdkMailError(RuntimeError):
    """cdk.veilimage.com API 调用失败"""

    def __init__(self, message, status_code=None, body="", retry_after=None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body
        self.retry_after = retry_after


def _parse_retry_after(value):
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        try:
            return float(raw)
        except ValueError:
            return raw


class CdkMail:
    """一个实例对应一个身份密钥（IDK-...）"""

    def __init__(self, identity_key, category="mixed", base_url=BASE,
                 alias_filter=None, use_split=False, timeout=30, proxy=None):
        self.identity_key = identity_key
        self.category = category
        self.base = base_url.rstrip("/")
        self.alias_filter = alias_filter or None
        self.use_split = bool(use_split)
        self.timeout = timeout
        self.last_claim = None
        self.s = cr.Session(timeout=timeout,
                            proxies={"http": proxy, "https": proxy} if proxy else None)

    def close(self):
        try:
            self.s.close()
        except Exception:
            pass

    def _auth_headers(self):
        return {"X-API-Identity": self.identity_key}

    # ---------- 基础请求 ----------

    def _req(self, method, url, auth=False, **kw):
        headers = dict(kw.pop("headers", None) or {})
        if auth:
            headers.update(self._auth_headers())
        r = self.s.request(method, url, headers=headers or None, **kw)
        if r.status_code >= 400:
            retry_after = _parse_retry_after(r.headers.get("Retry-After"))
            raise CdkMailError(
                f"{method} {url} {r.status_code}: {r.text[:160]}",
                status_code=r.status_code,
                body=r.text,
                retry_after=retry_after,
            )
        try:
            return r.json() or {}
        except Exception:
            return {}

    # ---------- 提取邮箱 (/api/v1/open/claim) ----------

    def claim_detail(self, quantity=1, category=None, request_id=None, alias_filter=None):
        """
        调用 POST /api/v1/open/claim?format=json 提取邮箱，返回完整 data 字典
        （含 order_id、request_id、charged、remaining_balance、items 等）。
        """
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
            raise ValueError(f"quantity 必须为正整数，收到: {quantity!r}")
        cat = category if category is not None else self.category
        if not cat:
            raise ValueError("category 不能为空")

        body = {"quantity": quantity, "category": cat}
        af = alias_filter if alias_filter is not None else self.alias_filter
        if af:
            body["alias_filter"] = af
        if request_id:
            body["request_id"] = request_id

        resp = self._req(
            "POST",
            self.base + "/api/v1/open/claim",
            auth=True,
            params={"format": "json"},
            json=body,
        )
        payload = resp.get("data") or {}
        items = payload.get("items") or []
        if not resp.get("success") or not items:
            raise CdkMailError(f"claim 返回异常: {resp}")
        self.last_claim = payload
        return payload

    def claim(self, quantity=1, category=None, request_id=None, alias_filter=None):
        """
        提取邮箱，返回 items 列表。库存不足时只返回实际可分配的数量，
        按实际数量扣费；一个都没有则抛错。
        """
        return self.claim_detail(
            quantity=quantity,
            category=category,
            request_id=request_id,
            alias_filter=alias_filter,
        )["items"]

    def claim_result(self, request_id):
        """查询幂等请求的结果：GET /api/v1/open/claim-result?request_id=..."""
        if not request_id:
            raise ValueError("request_id 不能为空")
        resp = self._req(
            "GET",
            self.base + "/api/v1/open/claim-result",
            auth=True,
            params={"request_id": request_id},
        )
        payload = resp.get("data")
        if not resp.get("success") or not payload:
            raise CdkMailError(f"claim-result 返回异常: {resp}")
        return payload

    def create(self, quantity=1, category=None, request_id=None,
               alias_filter=None, use_split=None):
        """与 TempMail.create 对齐：取一个邮箱，id 存收件 API 供 wait_otp 轮询"""
        payload = self.claim_detail(
            quantity=quantity,
            category=category,
            request_id=request_id,
            alias_filter=alias_filter,
        )
        it = payload["items"][0]
        split = self.use_split if use_split is None else bool(use_split)
        if split and it.get("split_email") and it.get("split_api"):
            email, receive_api = it["split_email"], it["split_api"]
        else:
            email, receive_api = it["email"], it["receive_api"]
        return {
            "id": receive_api,
            "email": email,
            "original_email": it["email"],
            "receive_api": it["receive_api"],
            "split_email": it.get("split_email"),
            "split_api": it.get("split_api"),
            "order_id": payload.get("order_id"),
            "request_id": payload.get("request_id"),
            "charged": payload.get("charged"),
            "remaining_balance": payload.get("remaining_balance"),
        }

    # ---------- 等验证码 ----------

    def code(self, receive_api):
        """
        读一次收件 API，返回 (code, data)；还没收到码时 code 为空。
        注意：不向第三方/收件 API 转发 X-API-Identity。
        """
        r = self.s.request("GET", receive_api)
        if r.status_code in (204, 404):
            return "", {}
        if r.status_code >= 400:
            raise CdkMailError(
                f"GET {receive_api} {r.status_code}: {r.text[:160]}",
                status_code=r.status_code,
                body=r.text,
                retry_after=_parse_retry_after(r.headers.get("Retry-After")),
            )
        try:
            data = r.json() or {}
        except Exception:
            data = {}

        rec = data.get("data") if isinstance(data.get("data"), dict) else data
        raw_code = rec.get("code") if rec.get("code") is not None else data.get("code")
        otp = str(raw_code).strip() if raw_code else ""
        if not otp:
            otp = extract_otp(
                rec.get("content") or "",
                rec.get("text") or "",
                rec.get("html") or "",
                rec.get("body") or "",
                rec.get("subject") or "",
                r.text if not data else "",
            ) or ""
        return otp, rec

    def wait_otp(self, receive_api, sender_contains=None, subject_contains=None,
                 timeout=180, poll_interval=5):
        """
        轮询 receive_api 等验证码。返回 (otp, data)。
        receive_api 由 claim 返回，已自带访问凭证，不需额外发送 X-API-Identity。
        """
        deadline = time.time() + timeout
        while True:
            otp, data = self.code(receive_api)
            if otp:
                sender = (
                    data.get("from_address")
                    or data.get("from")
                    or data.get("sender")
                    or ""
                )
                subject = data.get("subject") or ""
                sender_ok = not sender_contains or sender_contains.lower() in sender.lower()
                subject_ok = not subject_contains or subject_contains.lower() in subject.lower()
                if sender_ok and subject_ok:
                    return otp, data
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            time.sleep(min(poll_interval, remaining))
        raise CdkMailError(f"等待验证码超时({timeout}s)")


if __name__ == "__main__":
    # 极简自检（警告：传入真实密钥会调用 /api/v1/open/claim 并实际扣费）
    import os
    import sys

    key = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("CDK_IDENTITY_KEY")
    if not key:
        print("用法: python -m musepy.cdkmail <IDK-...> [category]   # 注意: 真实密钥会实际扣费")
        sys.exit(1)
    cm = CdkMail(key, category=sys.argv[2] if len(sys.argv) > 2 else "mixed")
    try:
        print("claimed =", cm.claim(1))
    finally:
        cm.close()
