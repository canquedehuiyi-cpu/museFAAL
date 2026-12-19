"""
LuckMail (mails.luckyous.com) 邮箱接码 / 邮箱购买 API 封装

文档: https://mails.luckyous.com/user/api-doc
llms.txt: https://mails.luckyous.com/llms.txt
官方 Python SDK: https://mails.luckyous.com/uploads/LuckMailSdk-Python.zip

鉴权（User OpenAPI）:
    普通模式（推荐）:
        X-API-Key: <api_key>
    HMAC 模式（可选，需 api_secret）:
        X-API-Key / X-Timestamp / X-Nonce / X-Signature
        X-Signature = HMAC-SHA256(api_secret, api_key + timestamp + nonce)

两种业务模式:
  1) 接码订单（Mode A，成功才扣费）:
       POST /api/v1/openapi/order/create
         {"project_code": "muse", "email_type": "ms_graph", "domain": "outlook.com",
          "specified_email": "my@outlook.com"}
       GET  /api/v1/openapi/order/{order_no}/code           轮询验证码
       POST /api/v1/openapi/order/{order_no}/cancel         取消待接码订单
  2) 购买邮箱（Mode B，立即扣费）:
       POST /api/v1/openapi/email/purchase
         {"project_code": "muse", "email_type": "ms_graph", "domain": "outlook.com", "quantity": 1}
       GET  /api/v1/openapi/email/token/{token}/code        轮询验证码（无需鉴权）

纯 HTTP，不依赖浏览器。
"""

import hashlib
import hmac
import secrets
import time

from curl_cffi import requests as cr

from .tempmail import OTP_PATTERNS, extract_otp

BASE = "https://mails.luckyous.com"

_ERROR_HINTS = {
    1001: "参数校验失败",
    1002: "缺少 API Key 或未登录",
    1003: "无权限",
    2001: "余额不足",
    2002: "项目不存在或已下线",
    2003: "无可用邮箱",
    2004: "订单不存在",
    2005: "订单已过期",
    5000: "服务端错误",
}


class LuckMailError(RuntimeError):
    """LuckMail API 调用失败"""


class LuckMail:
    """LuckMail 客户端。mode: order=接码订单 / purchase=购买邮箱"""

    def __init__(self, api_key="", api_secret="", base_url=BASE,
                 project_code="muse", mode="order", email_type="ms_graph",
                 domain="", specified_email="", timeout=30, proxy=None):
        self.base = (base_url or BASE).rstrip("/")
        self.api_key = (api_key or "").strip()
        self.api_secret = (api_secret or "").strip()
        self.project_code = (project_code or "muse").strip()
        self.mode = (mode or "order").strip().lower()
        self.email_type = (email_type or "").strip()
        self.domain = (domain or "").strip()
        self.specified_email = (specified_email or "").strip()
        self.timeout = timeout
        self.s = cr.Session(timeout=timeout,
                            proxies={"http": proxy, "https": proxy} if proxy else None)
        self.s.headers.update({"Accept": "application/json"})
        self._token = ""
        self._order_no = ""
        self._email = ""
        self._baseline_message_id = ""

    def close(self):
        try:
            self.s.close()
        except Exception:
            pass

    # ---------- 基础请求 ----------

    def _auth_headers(self):
        headers = {}
        if not self.api_key:
            return headers
        headers["X-API-Key"] = self.api_key
        if self.api_secret:
            ts = str(int(time.time()))
            nonce = secrets.token_hex(16)
            sig = hmac.new(
                self.api_secret.encode("utf-8"),
                f"{self.api_key}{ts}{nonce}".encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            headers["X-Timestamp"] = ts
            headers["X-Nonce"] = nonce
            headers["X-Signature"] = sig
        return headers

    def _req(self, method, path, json_body=None, params=None, auth=True):
        headers = self._auth_headers() if auth else {}
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        r = self.s.request(method, self.base + path, json=json_body,
                           params=params, headers=headers)
        try:
            data = r.json() or {}
        except Exception:
            data = {}
        if r.status_code >= 400:
            msg = data.get("message") if isinstance(data, dict) else None
            raise LuckMailError(f"{method} {path} {r.status_code}: {msg or r.text[:200]}")
        if isinstance(data, dict) and data.get("code") not in (0, None):
            code = data.get("code")
            msg = data.get("message") or ""
            hint = _ERROR_HINTS.get(code)
            if hint:
                msg = f"{msg}（{hint}）" if msg else hint
            raise LuckMailError(f"{method} {path} code={code}: {msg}")
        return data.get("data") if isinstance(data, dict) else data

    # ---------- 账户 / 项目 ----------

    def get_balance(self):
        return self._req("GET", "/api/v1/openapi/balance")

    def get_projects(self, page=1, page_size=500):
        data = self._req("GET", "/api/v1/openapi/projects",
                         params={"page": page, "page_size": page_size})
        return (data or {}).get("list") or []

    def resolve_project(self, wanted=""):
        """在已上线项目中查找项目（缺省找 muse，找不到退回通用项目 all）。"""
        wanted = (wanted or self.project_code or "muse").strip().lower()
        projects = self.get_projects()
        for p in projects:
            code = str(p.get("code") or "").strip().lower()
            name = str(p.get("name") or "").strip().lower()
            if code == wanted or name == wanted:
                return p
        for p in projects:
            code = str(p.get("code") or "").strip().lower()
            name = str(p.get("name") or "").strip().lower()
            if "muse" in code or "muse" in name:
                return p
        # LuckMail 没有 muse 专属项目时，用「所有码」通用项目收验证码
        for p in projects:
            if str(p.get("code") or "").strip().lower() == "all":
                return p
        avail = ", ".join(f"{p.get('code')}({p.get('name')})" for p in projects[:40])
        raise LuckMailError(f"LuckMail 未找到项目 {wanted!r}；可用项目: {avail or '无'}")

    def pick_private_email(self, domain=""):
        """从用户私有邮箱池挑一个可用的 Outlook/Hotmail（优先未用过的）。"""
        data = self._req("GET", "/api/v1/openapi/emails",
                         params={"page": 1, "page_size": 100, "status": 1}) or {}
        items = data.get("list") or []
        cands = []
        for x in items:
            if int(x.get("status") or 0) != 1:
                continue
            addr = str(x.get("address") or "").strip()
            typ = str(x.get("type") or "").strip().lower()
            dm = str(x.get("domain") or addr.split("@")[-1]).strip().lower()
            if not addr or typ not in ("ms_imap", "ms_graph", "microsoft"):
                continue
            if domain and dm != domain.strip().lower():
                continue
            if not domain and not (dm.startswith("outlook.") or dm.startswith("hotmail.")):
                continue
            cands.append(x)
        if not cands:
            return ""
        cands.sort(key=lambda x: (int(x.get("total_used") or 0), -int(x.get("id") or 0)))
        return str(cands[0].get("address") or "").strip()

    # ---------- Mode A: 接码订单 ----------

    def create_order(self, project_code=None, email_type=None, domain=None,
                     specified_email=None):
        body = {"project_code": project_code or self.project_code}
        et = self.email_type if email_type is None else email_type
        dm = self.domain if domain is None else domain
        se = self.specified_email if specified_email is None else specified_email
        if et:
            body["email_type"] = et
        if dm:
            body["domain"] = dm
        if se:
            body["specified_email"] = se
        return self._req("POST", "/api/v1/openapi/order/create", json_body=body) or {}

    def get_order_code(self, order_no):
        return self._req("GET", f"/api/v1/openapi/order/{order_no}/code") or {}

    def cancel_order(self, order_no):
        return self._req("POST", f"/api/v1/openapi/order/{order_no}/cancel") or {}

    # ---------- Mode B: 购买邮箱 ----------

    def purchase_emails(self, project_code=None, email_type=None, domain=None, quantity=1):
        body = {"project_code": project_code or self.project_code, "quantity": int(quantity)}
        et = self.email_type if email_type is None else email_type
        dm = self.domain if domain is None else domain
        if et:
            body["email_type"] = et
        if dm:
            body["domain"] = dm
        return self._req("POST", "/api/v1/openapi/email/purchase", json_body=body) or {}

    def get_token_code(self, token):
        return self._req("GET", f"/api/v1/openapi/email/token/{token}/code", auth=False) or {}

    def get_token_alive(self, token):
        return self._req("GET", f"/api/v1/openapi/email/token/{token}/alive", auth=False) or {}

    def get_token_mails(self, token):
        return self._req("GET", f"/api/v1/openapi/email/token/{token}/mails", auth=False) or {}

    # ---------- Muse 适配：create / wait_otp ----------

    def _is_purchase(self):
        return self.mode in ("purchase", "buy", "email", "mailbox")

    def create(self, domain=None):
        """
        创建接码订单或购买一个邮箱。
        返回 {"id": "order:<no>" 或 "token:<tok>", "token": ..., "email": ...}
        """
        if self._is_purchase():
            data = self.purchase_emails(domain=domain if domain is not None else self.domain)
            purchases = data.get("purchases") or []
            if not purchases:
                raise LuckMailError(f"purchase 返回异常: {data}")
            item = purchases[0]
            token = str(item.get("token") or "").strip()
            email = str(item.get("email_address") or "").strip()
            if not token or not email:
                raise LuckMailError(f"purchase 缺少 token/email: {item}")
            self._token = token
            self._email = email
            # 记录购买时已有最新邮件的 message_id，避免把旧验证码当新验证码
            try:
                cur = self.get_token_code(token)
                mail = cur.get("mail") or {}
                self._baseline_message_id = str(mail.get("message_id") or "")
            except Exception:
                self._baseline_message_id = ""
            return {
                "id": f"token:{token}",
                "token": token,
                "email": email,
                "price": item.get("price"),
                "total_cost": data.get("total_cost"),
                "balance_after": data.get("balance_after"),
                "mode": "purchase",
            }

        proj = self.resolve_project(self.project_code)
        code = str(proj.get("code") or self.project_code)
        self.project_code = code
        # 未指定邮箱时，默认用用户私有邮箱池里的 Outlook/Hotmail（不额外购买邮箱）
        auto_picked = False
        if not self.specified_email:
            picked = self.pick_private_email(self.domain)
            if picked:
                self.specified_email = picked
                auto_picked = True
        try:
            data = self.create_order(project_code=code)
        except LuckMailError:
            if not auto_picked:
                raise
            # 自动挑选的私有邮箱可能不允许指定，清空后由平台自动分配
            self.specified_email = ""
            data = self.create_order(project_code=code)
        order_no = str(data.get("order_no") or "").strip()
        email = str(data.get("email_address") or "").strip()
        if not order_no or not email:
            raise LuckMailError(f"order/create 返回异常: {data}")
        self._order_no = order_no
        self._email = email
        return {
            "id": f"order:{order_no}",
            "order_no": order_no,
            "token": order_no,
            "email": email,
            "specified_email": self.specified_email,
            "price": data.get("price"),
            "timeout_seconds": data.get("timeout_seconds"),
            "mode": "order",
            "project": data.get("project") or proj.get("name") or code,
        }

    def wait_otp(self, box_id, sender_contains=None, subject_contains=None,
                 timeout=180, poll_interval=3, since_ms=None, patterns=None):
        """轮询 LuckMail 验证码。box_id 为 create() 返回的 id。返回 (otp, detail)。"""
        pats = patterns or OTP_PATTERNS
        deadline = time.time() + timeout
        box_id = str(box_id or "")
        while time.time() < deadline:
            if box_id.startswith("order:"):
                order_no = box_id.split(":", 1)[1] or self._order_no
                data = self.get_order_code(order_no)
                status = str(data.get("status") or "").lower()
                if status == "success":
                    sender = str(data.get("mail_from") or "")
                    subject = str(data.get("mail_subject") or "")
                    html = str(data.get("mail_body_html") or "")
                    otp = str(data.get("verification_code") or "").strip()
                    if not otp:
                        otp = extract_otp("", html, subject, patterns=pats) or ""
                    if otp:
                        if sender_contains and sender_contains.lower() not in sender.lower():
                            pass
                        elif subject_contains and subject_contains.lower() not in subject.lower():
                            pass
                        else:
                            detail = {
                                "from_address": sender,
                                "subject": subject,
                                "content": html,
                                "html": html,
                                "date": int(time.time() * 1000),
                            }
                            return otp, detail
                elif status in ("timeout", "cancelled", "canceled"):
                    raise LuckMailError(f"LuckMail 订单状态 {status}（order_no={order_no}）")

            elif box_id.startswith("token:"):
                token = box_id.split(":", 1)[1] or self._token
                data = self.get_token_code(token)
                mail = data.get("mail") or {}
                msg_id = str(mail.get("message_id") or "")
                otp = str(data.get("verification_code") or "").strip()
                sender = str(mail.get("from") or "")
                subject = str(mail.get("subject") or "")
                text = str(mail.get("body_text") or "")
                html = str(mail.get("body_html") or "")
                if not otp and mail:
                    otp = extract_otp(text, html, subject, patterns=pats) or ""
                if otp and msg_id != self._baseline_message_id:
                    if sender_contains and sender_contains.lower() not in sender.lower():
                        pass
                    elif subject_contains and subject_contains.lower() not in subject.lower():
                        pass
                    else:
                        detail = {
                            "from_address": sender,
                            "subject": subject,
                            "content": text or html,
                            "html": html,
                            "date": int(time.time() * 1000),
                            "message_id": msg_id,
                        }
                        return otp, detail

            else:
                raise LuckMailError(f"未知的 LuckMail 收件标识: {box_id!r}")

            time.sleep(poll_interval)

        # 超时后尝试取消待接码订单，避免占用邮箱
        if box_id.startswith("order:"):
            try:
                self.cancel_order(box_id.split(":", 1)[1])
            except Exception:
                pass
        raise LuckMailError(f"等待验证码超时({timeout}s)")


if __name__ == "__main__":
    # 自检: python -m musepy.luckmail <API_KEY> [API_SECRET]
    import os
    import sys

    key = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("LUCKMAIL_API_KEY", "")
    sec = sys.argv[2] if len(sys.argv) > 2 else os.environ.get("LUCKMAIL_API_SECRET", "")
    if not key:
        print("用法: python -m musepy.luckmail <API_KEY> [API_SECRET]   # 或设 LUCKMAIL_API_KEY")
        sys.exit(1)
    c = LuckMail(key, sec)
    print("balance =", c.get_balance())
    projs = c.get_projects()
    print("projects =", [(p.get("code"), p.get("name")) for p in projs])
    try:
        print("muse project =", c.resolve_project())
    except LuckMailError as e:
        print("muse project error:", e)
    c.close()
