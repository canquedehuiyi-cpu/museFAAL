"""
Catchmail 临时邮箱 API 封装 (https://catchmail.io)

公开 REST API，无 Key：
  GET  /api/v1/mailbox?address={email}
  GET  /api/v1/message/{id}?mailbox={email}
"""

from __future__ import annotations

import random
import string
import time
from datetime import datetime, timezone

from curl_cffi import requests as cr

from .tempmail import OTP_PATTERNS, extract_otp

BASE = "https://api.catchmail.io"
DEFAULT_DOMAIN = "catchmail.io"


class CatchmailError(RuntimeError):
    """catchmail.io API 调用失败"""


def _random_local(length=10):
    alphabet = string.ascii_lowercase + string.digits
    return random.choice(string.ascii_lowercase) + "".join(random.choice(alphabet) for _ in range(length - 1))


def _parse_time(raw):
    if raw is None or raw == "":
        return 0
    if isinstance(raw, (int, float)):
        value = float(raw)
        return int(value if value < 1e12 else value)
    text = str(raw).strip()
    if text.isdigit():
        return int(float(text))
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return int(datetime.strptime(text.replace("Z", ""), fmt).replace(tzinfo=timezone.utc).timestamp() * 1000)
        except ValueError:
            continue
    return 0


class Catchmail:
    """Catchmail 客户端，接口对齐 TempMail / TempMailLol。"""

    def __init__(self, base_url=BASE, timeout=20, proxy=None):
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self.s = cr.Session(
            timeout=timeout,
            proxies={"http": proxy, "https": proxy} if proxy else None,
        )
        self.s.headers.update({"Accept": "application/json"})

    def close(self):
        try:
            self.s.close()
        except Exception:
            pass

    def _req(self, method, path, params=None):
        r = self.s.request(method, self.base + path, params=params)
        if r.status_code >= 400:
            raise CatchmailError(f"{method} {path} {r.status_code}: {r.text[:160]}")
        try:
            return r.json() or {}
        except Exception:
            return {}

    def create(self, name=None, domain=None, expiry=None):
        local = (name or "").strip() or _random_local()
        domain = (domain or DEFAULT_DOMAIN).strip() or DEFAULT_DOMAIN
        email = f"{local}@{domain}"
        return {"id": email, "email": email}

    def messages(self, email):
        payload = self._req("GET", "/api/v1/mailbox", params={"address": email})
        rows = payload.get("messages")
        return rows if isinstance(rows, list) else []

    def message_detail(self, email, message_id):
        return self._req("GET", f"/api/v1/message/{message_id}", params={"mailbox": email})

    def wait_otp(self, email, sender_contains=None, subject_contains=None,
                 timeout=180, poll_interval=4, since_ms=None, patterns=None):
        since = since_ms if since_ms is not None else int(time.time() * 1000)
        pats = patterns or OTP_PATTERNS
        deadline = time.time() + timeout
        seen = set()
        while time.time() < deadline:
            try:
                rows = self.messages(email)
            except CatchmailError:
                time.sleep(poll_interval)
                continue
            for m in rows:
                if not isinstance(m, dict):
                    continue
                msg_id = str(m.get("id") or "")
                if not msg_id or msg_id in seen:
                    continue
                seen.add(msg_id)
                date = _parse_time(m.get("date") or m.get("received_at"))
                if date and date < since:
                    continue
                try:
                    detail = self.message_detail(email, msg_id)
                except CatchmailError:
                    detail = {}
                full = {**m, **detail}
                sender = str(full.get("from") or full.get("from_address") or full.get("from_addr") or "")
                subject = str(full.get("subject") or "")
                if sender_contains and sender_contains.lower() not in sender.lower():
                    continue
                if subject_contains and subject_contains.lower() not in subject.lower():
                    continue
                body = ""
                for field in ("text", "content", "body", "bodyText", "textBody", "excerpt", "snippet"):
                    value = full.get(field)
                    if isinstance(value, str) and value.strip():
                        body += "\n" + value
                html = full.get("html") or full.get("htmlBody") or full.get("bodyHtml") or ""
                html = str(html) if isinstance(html, str) else ""
                otp = extract_otp(body, html, subject, patterns=pats)
                if otp:
                    return otp, {
                        "from_address": sender,
                        "subject": subject,
                        "content": body,
                        "html": html,
                        "date": date,
                    }
            time.sleep(poll_interval)
        raise CatchmailError(f"等待验证码超时({timeout}s)")


if __name__ == "__main__":
    tm = Catchmail()
    box = tm.create()
    print("created =", box)
    print("messages =", len(tm.messages(box["id"])))
    tm.close()
