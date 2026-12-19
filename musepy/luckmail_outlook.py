"""
LuckMail 私有 Outlook 邮箱 + Microsoft Graph 直连收码

背景：LuckMail 目前没有 muse 专属项目；通用项目 all 对该 API Key 无权限。
但 LuckMail 的「我的私有邮箱」里已经导入了一批用户自有的 Outlook/Hotmail
（ms_imap / ms_graph），可通过 OpenAPI 取到 address / client_id / refresh_token，
再直接用 Microsoft Graph 读收件箱验证码，不需要购买新邮箱。

流程:
  1. GET /api/v1/openapi/emails?status=1 取私有邮箱列表
  2. 按 specified_email（可选）或自动挑选：优先 total_used 少、能成功换取 Graph token 的 outlook/hotmail
  3. POST https://login.microsoftonline.com/common/oauth2/v2.0/token 用 refresh_token 换 access_token
  4. GET  https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages 轮询新邮件并提取验证码

纯 HTTP，不依赖浏览器。
"""

import html as html_lib
import re
import time

from curl_cffi import requests as cr

from .luckmail import LuckMail, LuckMailError
from .tempmail import OTP_PATTERNS, extract_otp

TOKEN_URL = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
GRAPH_MAIL_URL = "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages"


class LuckMailOutlookError(RuntimeError):
    """LuckMail 私有 Outlook / Graph 收码失败"""


def _strip_html(html):
    if not html:
        return ""
    # 先反转义 HTML 实体（Meta 邮件会把汉字写成 &#35388; 这类数字实体），再做去标签
    text = html_lib.unescape(html or "")
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_lib.unescape(text).replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


class LuckMailOutlook:
    """使用 LuckMail 私有邮箱池里的 Outlook 账号收验证码"""

    def __init__(self, api_key="", api_secret="", base_url=None, specified_email="",
                 domain="", proxy=None, timeout=30):
        self.lm = LuckMail(api_key=api_key, api_secret=api_secret,
                           base_url=base_url or "https://mails.luckyous.com")
        self.specified_email = (specified_email or "").strip().lower()
        self.domain = (domain or "").strip().lower()
        self.timeout = timeout
        self.s = cr.Session(timeout=timeout,
                            proxies={"http": proxy, "https": proxy} if proxy else None)
        self.s.headers.update({"Accept": "application/json"})
        self.account = None
        self.token = ""
        self.token_exp = 0.0
        self.baseline_id = ""
        self.baseline_dt = ""
        self.email = ""

    def close(self):
        try:
            self.s.close()
        except Exception:
            pass
        self.lm.close()

    # ---------- 账号 ----------

    def _list_private_emails(self):
        params = {"page": 1, "page_size": 100, "status": 1}
        if self.specified_email:
            params["keyword"] = self.specified_email
        data = self.lm._req("GET", "/api/v1/openapi/emails", params=params) or {}
        return data.get("list") or []

    def _candidates(self):
        items = self._list_private_emails()
        out = []
        for x in items:
            if int(x.get("status") or 0) != 1:
                continue
            addr = str(x.get("address") or "").strip()
            typ = str(x.get("type") or "").strip().lower()
            if not addr or typ not in ("ms_imap", "ms_graph", "microsoft"):
                continue
            if not (x.get("refresh_token") and x.get("client_id")):
                continue
            dm = str(x.get("domain") or addr.split("@")[-1]).strip().lower()
            if self.specified_email:
                if addr.lower() != self.specified_email:
                    continue
            else:
                if self.domain:
                    if dm != self.domain:
                        continue
                elif not (dm.startswith("outlook.") or dm.startswith("hotmail.")):
                    continue
            out.append(x)
        out.sort(key=lambda x: (int(x.get("total_used") or 0), -int(x.get("id") or 0)))
        return out

    def _refresh_token(self, acc):
        """用 refresh_token 换 Graph access_token。每次用新连接，避免同一连接连续刷新触发微软请求循环限制。"""
        s = cr.Session(timeout=self.timeout,
                       proxies=getattr(self.s, "proxies", None) or None)
        try:
            r = s.post(TOKEN_URL, data={
                "client_id": acc.get("client_id") or "",
                "grant_type": "refresh_token",
                "refresh_token": acc.get("refresh_token") or "",
                "scope": "https://graph.microsoft.com/Mail.Read offline_access",
            })
        finally:
            try:
                s.close()
            except Exception:
                pass
        try:
            d = r.json()
        except Exception:
            d = {}
        if r.status_code != 200 or not d.get("access_token"):
            desc = str(d.get("error_description") or d.get("error") or r.text[:160])
            desc = desc.replace("\r", " ").replace("\n", " ")
            raise LuckMailOutlookError(f"refresh_token 换 token 失败 ({r.status_code}): {desc[:160]}")
        self.token = str(d["access_token"])
        self.token_exp = time.time() + max(300, int(d.get("expires_in") or 3600) - 60)

    def _ensure_token(self, acc, force=False):
        if force or not self.token or time.time() >= self.token_exp:
            self._refresh_token(acc)

    def _graph_list(self, acc, top=10, force_token=False):
        self._ensure_token(acc, force=force_token)
        resp = self.s.get(GRAPH_MAIL_URL, headers={
            "Authorization": f"Bearer {self.token}",
            "Prefer": 'outlook.body-content-type="html"',
        }, params={
            "$top": str(top),
            "$orderby": "receivedDateTime desc",
            "$select": "id,subject,from,receivedDateTime,bodyPreview,body",
        })
        if resp.status_code == 401:
            self._ensure_token(acc, force=True)
            resp = self.s.get(GRAPH_MAIL_URL, headers={
                "Authorization": f"Bearer {self.token}",
                "Prefer": 'outlook.body-content-type="html"',
            }, params={
                "$top": str(top),
                "$orderby": "receivedDateTime desc",
                "$select": "id,subject,from,receivedDateTime,bodyPreview,body",
            })
        if resp.status_code != 200:
            raise LuckMailOutlookError(f"Graph 读信失败 HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            data = resp.json()
        except Exception:
            data = {}
        rows = data.get("value")
        return rows if isinstance(rows, list) else []

    # ---------- Muse 适配：create / wait_otp ----------

    def create(self, domain=None):
        dom = (domain or self.domain or "").strip().lower()
        if dom and not self.domain:
            self.domain = dom
        cands = self._candidates()
        if not cands:
            raise LuckMailOutlookError(
                "LuckMail 私有邮箱池里没有可用的 Outlook/Hotmail（需要 status=1 且带 refresh_token/client_id）；"
                "请在 https://mails.luckyous.com 的私有邮箱里导入自己的 Outlook 邮箱"
            )
        last_err = ""
        for idx, acc in enumerate(cands[:200]):
            addr = str(acc.get("address") or "").strip()
            try:
                self._refresh_token(acc)
                rows = self._graph_list(acc, top=5)
                # 自动挑选时跳过已经收过 Meta/Muse 验证码的邮箱，避免重复用同一个号
                if not self.specified_email:
                    used_for_meta = False
                    for m in rows:
                        frm = ((m.get("from") or {}).get("emailAddress") or {}) if isinstance(m.get("from"), dict) else {}
                        sender = str((frm or {}).get("address") or "").lower()
                        subj = str(m.get("subject") or "").lower()
                        if "account.meta.com" in sender or "meta" in subj or "muse" in subj:
                            used_for_meta = True
                            break
                    if used_for_meta:
                        last_err = f"{addr}: 已收过 Meta/Muse 邮件，跳过"
                        continue
                self.account = acc
                self.email = addr
                self.baseline_id = str(rows[0].get("id") or "") if rows else ""
                self.baseline_dt = str(rows[0].get("receivedDateTime") or "") if rows else ""
                return {"id": addr, "email": addr, "type": acc.get("type") or ""}
            except Exception as e:
                last_err = f"{addr}: {e}"
                # 间隔 1s，避免同一 client_id 连续刷新触发 Microsoft 请求循环限制
                time.sleep(1.0)
                continue
        raise LuckMailOutlookError(f"私有 Outlook 邮箱都不可用（最后一个错误: {last_err}）")

    def wait_otp(self, box_id, sender_contains=None, subject_contains=None,
                 timeout=180, poll_interval=3, since_ms=None, patterns=None):
        """轮询 Graph 收件箱，返回 (otp, detail)。只认 create() 之后收到的新邮件。"""
        if not self.account:
            raise LuckMailOutlookError("请先调用 create() 选定邮箱")
        pats = patterns or OTP_PATTERNS
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                rows = self._graph_list(self.account, top=10)
            except Exception as e:
                if "401" in str(e):
                    try:
                        self._ensure_token(self.account, force=True)
                    except Exception:
                        pass
                    time.sleep(poll_interval)
                    continue
                raise
            for m in rows:
                mid = str(m.get("id") or "")
                if not mid or mid == self.baseline_id:
                    continue
                rdt = str(m.get("receivedDateTime") or "")
                if self.baseline_dt and rdt and rdt <= self.baseline_dt:
                    continue
                frm = m.get("from") or {}
                addr_obj = frm.get("emailAddress") if isinstance(frm, dict) else {}
                sender = str((addr_obj or {}).get("address") or "")
                subject = str(m.get("subject") or "")
                if sender_contains and sender_contains.lower() not in sender.lower():
                    continue
                if subject_contains and subject_contains.lower() not in subject.lower():
                    continue
                body_obj = m.get("body") if isinstance(m.get("body"), dict) else {}
                html = str(body_obj.get("content") or "")
                text = _strip_html(html) or str(m.get("bodyPreview") or "")
                otp = extract_otp(text, _strip_html(str(m.get("bodyPreview") or "")), subject, patterns=pats)
                if otp:
                    detail = {
                        "from_address": sender,
                        "subject": subject,
                        "content": text,
                        "html": html,
                        "date": rdt,
                        "message_id": mid,
                    }
                    # 推进基线，下一次 wait_otp 只认更新的邮件（例如后续 2FA 登录验证码）
                    self.baseline_id = mid
                    self.baseline_dt = rdt or self.baseline_dt
                    return otp, detail
            time.sleep(poll_interval)
        raise LuckMailOutlookError(f"等待验证码超时({timeout}s)")


if __name__ == "__main__":
    # 自检: python -m musepy.luckmail_outlook <API_KEY> [outlook地址]
    import os
    import sys

    key = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("LUCKMAIL_API_KEY", "")
    addr = sys.argv[2] if len(sys.argv) > 2 else os.environ.get("LUCKMAIL_SPECIFIED_EMAIL", "")
    if not key:
        print("用法: python -m musepy.luckmail_outlook <API_KEY> [outlook地址]")
        sys.exit(1)
    c = LuckMailOutlook(key, specified_email=addr)
    print("create =", c.create())
    print("latest_sender_check_ok, baseline_dt =", c.baseline_dt)
    c.close()
