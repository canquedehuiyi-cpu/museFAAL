"""
tempmail.lol (tempmaillol) 临时邮箱 API 封装

文档: https://tempmail.lol/docs
免费账号即可创建收件箱（2026-11-26 起必须带 API Key）:
    Authorization: Bearer tempmail.xxxx

v2 接口（简单稳定）:
    POST /v2/inbox/create  {"prefix"?: str, "domain"?: str} -> {"address", "token"}
    GET  /v2/inbox?token=<token>                           -> {"emails": [...], "expired": bool}
v2 每次拉取会清空已返回的邮件，所以轮询间隔不要太短。

纯 HTTP，不依赖浏览器。
"""

import time

from curl_cffi import requests as cr

from .tempmail import OTP_PATTERNS, extract_otp

BASE = "https://api.tempmail.lol"


class TempMailLolError(RuntimeError):
    """tempmail.lol API 调用失败"""


class TempMailLol:
    """一个实例对应一个 tempmail.lol API Key（免费账号即可）"""

    def __init__(self, api_key="", base_url=BASE, timeout=30, proxy=None):
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self.s = cr.Session(timeout=timeout,
                            proxies={"http": proxy, "https": proxy} if proxy else None)
        self.s.headers.update({"Accept": "application/json"})
        if api_key:
            self.s.headers.update({"Authorization": f"Bearer {api_key}"})

    def close(self):
        try:
            self.s.close()
        except Exception:
            pass

    def _req(self, method, path, json_body=None, params=None):
        r = self.s.request(method, self.base + path, json=json_body, params=params)
        if r.status_code >= 400:
            msg = ""
            try:
                data = r.json() or {}
                err = data.get("error")
                if isinstance(err, dict):
                    msg = err.get("message") or err.get("code") or ""
                elif err:
                    msg = str(err)
            except Exception:
                msg = r.text[:160]
            if r.status_code in (401, 403) or "account" in msg.lower() or "API key" in msg:
                msg = (msg + "（tempmail.lol 需要免费账号 API Key：https://tempmail.lol/account ）").strip()
            raise TempMailLolError(f"{method} {path} {r.status_code}: {msg or r.text[:160]}")
        try:
            return r.json() or {}
        except Exception:
            return {}

    # ---------- 邮箱 ----------

    def create(self, prefix=None, domain=None):
        """创建临时邮箱。返回 {"id": token, "token": token, "email": address}"""
        body = {}
        if prefix:
            body["prefix"] = prefix
        if domain:
            body["domain"] = domain
        data = self._req("POST", "/v2/inbox/create", json_body=body)
        address = (data.get("address") or "").strip()
        token = (data.get("token") or "").strip()
        if not address or not token:
            raise TempMailLolError(f"create 返回异常: {data}")
        return {"id": token, "token": token, "email": address}

    def messages(self, token):
        """拉取并消费收件箱邮件。返回 {"emails": [...], "expired": bool}"""
        data = self._req("GET", "/v2/inbox", params={"token": token})
        emails = data.get("emails")
        if not isinstance(emails, list):
            emails = []
        return {"emails": emails, "expired": bool(data.get("expired"))}

    # ---------- 等验证码 ----------

    def wait_otp(self, token, sender_contains=None, subject_contains=None,
                 timeout=180, poll_interval=3, since_ms=None, patterns=None):
        """
        轮询收件箱，从新邮件里提取验证码。返回 (otp, message)。
        只认 since_ms 之后收到的邮件（date 为毫秒时间戳），避免把旧邮件的码当成本次的。
        """
        since = since_ms if since_ms is not None else int(time.time() * 1000)
        pats = patterns or OTP_PATTERNS
        deadline = time.time() + timeout
        while time.time() < deadline:
            data = self.messages(token)
            for m in data.get("emails") or []:
                if not isinstance(m, dict):
                    continue
                try:
                    received = int(m.get("date") or 0)
                except (TypeError, ValueError):
                    received = 0
                if received and received < since:
                    continue
                sender = str(m.get("from") or "")
                subject = str(m.get("subject") or "")
                if sender_contains and sender_contains.lower() not in sender.lower():
                    continue
                if subject_contains and subject_contains.lower() not in subject.lower():
                    continue
                body = str(m.get("body") or "")
                html = str(m.get("html") or "")
                otp = extract_otp(body, html, subject, patterns=pats)
                if otp:
                    detail = {
                        "from_address": sender,
                        "subject": subject,
                        "content": body,
                        "html": html,
                        "date": received,
                    }
                    return otp, detail
            if data.get("expired"):
                raise TempMailLolError("临时邮箱已过期")
            time.sleep(poll_interval)
        raise TempMailLolError(f"等待验证码超时({timeout}s)")


if __name__ == "__main__":
    # 极简自检: python -m musepy.tempmaillol <API_KEY>
    import os
    import sys

    key = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("TEMPMAIL_LOL_API_KEY")
    if not key:
        print("用法: python -m musepy.tempmaillol <API_KEY>   # 或设 TEMPMAIL_LOL_API_KEY")
        sys.exit(1)
    tm = TempMailLol(key)
    box = tm.create()
    print("created =", box)
    tm.close()
