"""
ThrowawayMail 临时邮箱 API 封装 (https://throwawaymail.app)

公开 REST API，无 Key：
  POST /api/mailboxes
  GET  /api/mailboxes/{id}/messages
  GET  /api/mailboxes/{id}/messages/{mid}
"""

from __future__ import annotations

import time

from curl_cffi import requests as cr

from .tempmail import OTP_PATTERNS, extract_otp

BASE = "https://throwawaymail.app"


class ThrowawayMailError(RuntimeError):
    """throwawaymail.app API 调用失败"""


def _parse_time_ms(raw):
    if raw is None or raw == "":
        return 0
    if isinstance(raw, (int, float)):
        value = float(raw)
        return int(value if value > 1e12 else value * 1000)
    text = str(raw).strip()
    if text.isdigit():
        value = float(text)
        return int(value if value > 1e12 else value * 1000)
    try:
        from datetime import datetime, timezone
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return 0


class ThrowawayMail:
    """ThrowawayMail 客户端，接口对齐 TempMail / TempMailLol。"""

    def __init__(self, base_url=BASE, timeout=20, proxy=None):
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self.s = cr.Session(timeout=timeout)  # keep temp-mail requests off target proxy
        self.s.headers.update({"Accept": "application/json"})

    def close(self):
        try:
            self.s.close()
        except Exception:
            pass

    def _req(self, method, path):
        r = self.s.request(method, self.base + path)
        if r.status_code >= 400:
            raise ThrowawayMailError(f"{method} {path} {r.status_code}: {r.text[:160]}")
        try:
            return r.json() or {}
        except Exception:
            return {}

    def create(self, name=None, domain=None, expiry=None):
        payload = self._req("POST", "/api/mailboxes")
        if isinstance(payload, list) and payload:
            payload = payload[0] if isinstance(payload[0], dict) else {}
        if not isinstance(payload, dict):
            raise ThrowawayMailError(f"create 返回异常: {str(payload)[:160]}")
        address = str(payload.get("address") or payload.get("email") or "").strip()
        mailbox_id = str(payload.get("mailbox_id") or payload.get("id") or "").strip()
        if not address or not mailbox_id:
            raise ThrowawayMailError(f"create 缺少 address/mailbox_id: {str(payload)[:160]}")
        return {"id": mailbox_id, "token": mailbox_id, "email": address, "expires_at": payload.get("expires_at")}

    def messages(self, mailbox_id):
        payload = self._req("GET", f"/api/mailboxes/{mailbox_id}/messages")
        if isinstance(payload, dict) and isinstance(payload.get("messages"), list):
            return [x for x in payload["messages"] if isinstance(x, dict)]
        return [x for x in payload if isinstance(x, dict)] if isinstance(payload, list) else []

    def message_detail(self, mailbox_id, message_id):
        payload = self._req("GET", f"/api/mailboxes/{mailbox_id}/messages/{message_id}")
        return payload if isinstance(payload, dict) else {}

    def wait_otp(self, mailbox_id, sender_contains=None, subject_contains=None,
                 timeout=180, poll_interval=4, since_ms=None, patterns=None):
        since = since_ms if since_ms is not None else int(time.time() * 1000)
        pats = patterns or OTP_PATTERNS
        deadline = time.time() + timeout
        seen = set()
        while time.time() < deadline:
            try:
                rows = self.messages(mailbox_id)
            except ThrowawayMailError:
                time.sleep(poll_interval)
                continue
            for m in rows:
                msg_id = str(m.get("message_id") or m.get("id") or "")
                if not msg_id or msg_id in seen:
                    continue
                seen.add(msg_id)
                date = _parse_time_ms(m.get("date") or m.get("created_at") or m.get("received_at"))
                if date and date < since:
                    continue
                try:
                    detail = self.message_detail(mailbox_id, msg_id)
                except ThrowawayMailError:
                    detail = {}
                full = {**m, **detail}
                sender = str(full.get("from") or full.get("from_address") or full.get("from_addr") or "")
                subject = str(full.get("subject") or "")
                if sender_contains and sender_contains.lower() not in sender.lower():
                    continue
                if subject_contains and subject_contains.lower() not in subject.lower():
                    continue
                body = ""
                for field in ("text", "body", "content", "bodyText", "textBody", "excerpt", "snippet"):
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
        raise ThrowawayMailError(f"等待验证码超时({timeout}s)")
