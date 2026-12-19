"""
muse.ai 注册与邀请码兑换协议客户端（纯 HTTP，无浏览器）

仅供协议研究与个人学习使用。使用前请自行确认目标站点的服务条款。
"""

import json
import random
import re
import time
import uuid

from curl_cffi import requests as cr

BASE = "https://muse.ai"

# onboarding 页面提交的 TOS 版本号，随站点更新可能变化
TOS_VERSION = "ntm_create_account:default_v1_meta_account_v3+docs_v2"

HEADERS_JSON = {
    "accept": "*/*",
    "content-type": "application/json",
    "origin": BASE,
    "referer": BASE + "/",
    "sec-fetch-site": "same-origin",
    "sec-fetch-mode": "cors",
    "sec-fetch-dest": "empty",
}
HEADERS_GET = {
    "accept": "*/*",
    "referer": BASE + "/",
    "sec-fetch-site": "same-origin",
    "sec-fetch-mode": "cors",
    "sec-fetch-dest": "empty",
}
HEADERS_HTML = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "sec-fetch-site": "same-origin",
    "sec-fetch-mode": "navigate",
    "sec-fetch-dest": "document",
}

# accept-tos 携带的披露文案（日文区）。不同 nux_type 对应不同文案。
DISCLOSURE_TEXT_JA = (
    "次に進むことで、Muse利用規約およびMetaのAI利用規約に同意するものとします。"
    "これには利用者の権利と責任に関する重要な情報が含まれています。"
    "プライバシーに関するMuseのアプローチについて詳しくはMuseプライバシーポリシーをご覧ください。"
)


class MuseError(RuntimeError):
    """协议流程中的可预期失败"""


class MuseClient:
    """一个账号 = 一个 Session（一个出口 IP）"""

    def __init__(self, proxy=None, impersonate="chrome131", lang="ja",
                 timeout=30, waterfall_id=None, session=None):
        self.fp = impersonate
        self.lang = lang
        self.proxy = proxy
        self.timeout = timeout
        self.waterfall_id = waterfall_id or _uuid()
        self.account_id = None
        self._owns_session = session is None
        if session is not None:
            # 由调用方提供传输层（如 Roxy 浏览器内的 BrowserSession），协议流程不变
            self.s = session
        else:
            self.s = cr.Session(impersonate=impersonate,
                                proxies={"http": proxy, "https": proxy} if proxy else None,
                                timeout=timeout)
        self.csrf = None
        self.password_encryption = None
        self.meta_session = {}

    # ---------- 基础设施 ----------

    def _h(self, base, extra=None):
        h = dict(base)
        h["accept-language"] = self.lang
        if extra:
            h.update(extra)
        return h

    def _json(self, resp):
        try:
            return resp.json() or {}
        except Exception:
            return {}

    def _remember_meta_session(self, data):
        """保存 auth_meta_session（frl_access_token / frl_account_id）供协议 2FA 使用。"""
        if not isinstance(data, dict):
            return
        ms = data.get("auth_meta_session")
        if isinstance(ms, dict) and ms.get("frl_access_token"):
            self.meta_session = {
                "frl_access_token": str(ms.get("frl_access_token") or ""),
                "frl_account_id": str(ms.get("frl_account_id") or ""),
            }
            if self.meta_session["frl_account_id"]:
                self.account_id = self.meta_session["frl_account_id"]

    def _remember_pw_key(self, data):
        """从接口响应里记录密码加密公钥（password_encryption: {key_id, public_key}）。"""
        if isinstance(data, dict) and isinstance(data.get("password_encryption"), dict):
            pe = data["password_encryption"]
            if "key_id" in pe and pe.get("public_key"):
                self.password_encryption = {
                    "keyId": int(pe.get("key_id")),
                    "publicKey": str(pe.get("public_key")),
                }

    def close(self):
        if not self._owns_session:
            return
        try:
            self.s.close()
        except Exception:
            pass

    # ---------- 注册流程 ----------

    def open_home(self):
        return self.s.get(BASE + "/", impersonate=self.fp,
                          headers=self._h(HEADERS_HTML))

    def restart(self, resume=False):
        """开启注册流程，返回 csrf_token"""
        r = self.s.post(BASE + "/api/auth/native/restart", impersonate=self.fp,
                        headers=self._h(HEADERS_JSON), data=json.dumps({"resume": resume}))
        if r.status_code != 201:
            raise MuseError(f"restart {r.status_code}: {r.text[:120]}")
        data = self._json(r)
        self._remember_pw_key(data)
        self.csrf = data.get("csrf_token")
        if not self.csrf:
            raise MuseError("restart 未返回 csrf_token")
        return self.csrf

    def _auth_headers(self):
        h = self._h(HEADERS_JSON)
        if self.csrf:
            h["X-Hatch-CSRF-Token"] = self.csrf
            h["X-Hatch-Waterfall-Id"] = self.waterfall_id
            h["X-Hatch-Caa-Reg-Entry-Point"] = "login_home"
        return h

    def send_otp(self, email):
        r = self.s.post(BASE + "/api/auth/native/send-otp", impersonate=self.fp,
                        headers=self._auth_headers(), data=json.dumps({"contact_point": email}))
        if r.status_code not in (200, 201):
            raise MuseError(f"send-otp {r.status_code}: {r.text[:120]}")
        data = self._json(r)
        self._remember_pw_key(data)
        self._remember_meta_session(data)
        return data

    def confirm_otp(self, code):
        """关键：supports_muse_link_transparency 必须为 true"""
        r = self.s.post(BASE + "/api/auth/native/confirm-otp", impersonate=self.fp,
                        headers=self._auth_headers(),
                        data=json.dumps({"otp_code": code,
                                         "remember_device": True,
                                         "supports_muse_link_transparency": True}))
        if r.status_code != 200:
            raise MuseError(f"confirm-otp {r.status_code}: {r.text[:120]}")
        data = self._json(r)
        self._remember_pw_key(data)
        self._remember_meta_session(data)
        return data

    def confirm_two_factor(self, method_id, code, remember_device=True):
        """提交 TOTP/恢复码完成登录 2FA（/api/auth/native/two-factor）。"""
        body = {
            "method_id": str(method_id),
            "code": str(code),
            "remember_device": remember_device,
        }
        r = self.s.post(BASE + "/api/auth/native/two-factor", impersonate=self.fp,
                        headers=self._auth_headers(), data=json.dumps(body))
        if r.status_code != 200:
            raise MuseError(f"two-factor {r.status_code}: {r.text[:120]}")
        data = self._json(r)
        self._remember_pw_key(data)
        self._remember_meta_session(data)
        return data

    def confirm_password(self, password, remember_device=True):
        """用密码登录已有账号（需先 restart -> send_otp），返回含 auth_meta_session 的响应。"""
        if not self.password_encryption:
            raise MuseError("缺少 password_encryption 公钥，请先调用 send_otp")
        from . import muse_pwd
        encrypted = muse_pwd.encrypt_password(
            password,
            self.password_encryption["keyId"],
            self.password_encryption["publicKey"],
        )
        body = {
            "password": encrypted,
            "remember_device": remember_device,
            "supports_muse_link_transparency": True,
            "security_key_related_origins": True,
        }
        r = self.s.post(BASE + "/api/auth/native/confirm-password", impersonate=self.fp,
                        headers=self._auth_headers(), data=json.dumps(body))
        if r.status_code != 200:
            raise MuseError(f"confirm-password {r.status_code}: {r.text[:120]}")
        data = self._json(r)
        self._remember_pw_key(data)
        self._remember_meta_session(data)
        return data

    def register_completion(self, date_of_birth, first_name, last_name, remember_device=True, password=None):
        """
        完成注册。注意字段语义：
          first_name = 名（given name）
          last_name  = 姓（family name）
        生日早于约 18 年前会被服务端拒绝（403）。
        传 password 时同时设置 Muse/Meta 账号密码（前端 register-completion 的 password 字段）。
        """
        body = {
            "date_of_birth": date_of_birth,
            "first_name": first_name,
            "last_name": last_name,
            "tos_content_version": TOS_VERSION,
            "remember_device": remember_device,
        }
        if password:
            body["password"] = password
        r = self.s.post(BASE + "/api/auth/native/register-completion", impersonate=self.fp,
                        headers=self._auth_headers(), data=json.dumps(body))
        if r.status_code != 200:
            raise MuseError(f"register-completion {r.status_code}: {r.text[:120]}")
        data = self._json(r)
        self.account_id = (data.get("auth_meta_session") or {}).get("frl_account_id")
        self._remember_meta_session(data)
        return data

    def session_cookie(self, name="hatch_sess"):
        for c in self.s.cookies.jar:
            if c.name == name:
                return c.value
        return None

    def export_cookies(self):
        """导出当前会话的所有 cookie 与正值过期时间戳，供持久化保存和同步。"""
        cookies = {}
        cookies_exp = {}
        for c in self.s.cookies.jar:
            if not c.name or not c.value:
                continue
            cookies[c.name] = c.value
            if isinstance(c.expires, (int, float)) and int(c.expires) > 0:
                cookies_exp[c.name] = int(c.expires)
        return cookies, cookies_exp

    def load_cookies(self, cookies, domain=".muse.ai"):
        """从已保存的 Profile 恢复 Cookie 到当前 Session。"""
        for name, value in (cookies or {}).items():
            if name and value:
                self.s.cookies.set(name, value, domain=domain)

    # ---------- 激活 ----------

    def accept_tos(self):
        """必须调用，否则后续 hatch 接口一律 403"""
        body = {
            "saw_meta_ai_tos": False,
            "client_request_timestamp": str(int(time.time())),
            "entry_point": "web_onboarding_flow",
            "nux_type": "ROW",
            "disclosure_version": "HATCH_ROW_v0",
            "disclosure_text": DISCLOSURE_TEXT_JA,
        }
        return self.s.post(BASE + "/api/hatch/accept-tos", impersonate=self.fp,
                           headers=self._h(HEADERS_JSON), data=json.dumps(body))

    def invite(self):
        return self.s.get(BASE + "/api/hatch/invite", impersonate=self.fp,
                          headers=self._h(HEADERS_GET))

    def is_live(self):
        """invite 200 = 有效账号；401/403 = 无 hatch 权限"""
        try:
            return self.invite().status_code == 200
        except Exception:
            return False

    def wake_vm(self):
        """必须调用，否则兑换会返回误导性的 invalid"""
        r = self.s.get(BASE + "/?aymh_complete=1", impersonate=self.fp,
                       headers=self._h(HEADERS_HTML))
        m = re.search(r'vmId[\\"]*:[\\"]*([0-9a-fA-F-]{36})', r.text)
        if not m:
            return None
        vm_id = m.group(1)
        self.s.post(BASE + "/api/hatch/vm/wake", impersonate=self.fp,
                    headers=self._h(HEADERS_JSON),
                    data=json.dumps({"vm_id": vm_id,
                                     "retry_count": 0,
                                     "connect_attempt_id": _uuid(),
                                     "wake_trigger": "mount",
                                     "open_id": _uuid(),
                                     "away_ms": 0}))
        return vm_id

    def stateful_sharing(self):
        return self.s.post(BASE + "/api/hatch/stateful-sharing", impersonate=self.fp,
                           headers=self._h(HEADERS_JSON), data="")

    # ---------- 兑换 ----------

    def redeem(self, code):
        """
        兑换邀请码。返回 (ok, reason)。
          reason: redeemed | already_redeemed | used_up | invalid
        """
        r = self.s.post(BASE + "/api/hatch/invite-code/redeem", impersonate=self.fp,
                        headers=self._h(HEADERS_JSON),
                        data=json.dumps({"code": code, "supportsRedemptionStatus": True}))
        if r.status_code == 200 and '"success":true' in r.text:
            return True, "redeemed"
        data = self._json(r)
        return False, data.get("reason") or f"http-{r.status_code}"

    def scratch_code(self):
        """兑换成功后刮出自己的邀请码"""
        r = self.s.post(BASE + "/api/hatch/invite", impersonate=self.fp,
                        headers=self._h(HEADERS_JSON), data="")
        if r.status_code != 200:
            return None
        return self._json(r).get("code")

    def get_own_invite_info(self):
        """只读获取当前账号自己的邀请码信息（不触发兑换或写入）。"""
        try:
            r = self.invite()
        except Exception as e:
            return {"ok": False, "status": None, "error": str(e)}
        if r.status_code != 200:
            return {"ok": False, "status": r.status_code, "raw": self._json(r)}
        data = self._json(r)
        code = (
            data.get("code")
            or data.get("invite_code")
            or data.get("referral_code")
            or ""
        )
        used_count = data.get("use_count")
        if used_count is None:
            used_count = data.get("used_count")
        if used_count is None:
            used_count = data.get("redemption_count")
        return {
            "ok": True,
            "status": 200,
            "code": str(code).strip() if code else "",
            "used_count": used_count,
            "max_uses": data.get("max_uses"),
            "uses_remaining": data.get("uses_remaining"),
            "has_redeemed_invite_code": data.get("has_redeemed_invite_code"),
            "raw": data,
        }


def _uuid():
    return str(uuid.uuid4())


def random_dob(min_year=1970, max_year=1999):
    return (f"{random.randint(min_year, max_year)}-"
            f"{random.randint(1, 12):02d}-"
            f"{random.randint(1, 28):02d}")
