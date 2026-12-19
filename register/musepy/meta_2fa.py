# -*- coding: utf-8 -*-
"""Meta 账号 2FA（TOTP）协议开启。

流程完全基于协议，不使用 Selenium 点击页面：
    1. 用 Muse 登录返回的 frl_access_token 调 auth.meta.com/hatch/session/bootstrap/ 建立 Meta 会话；
    2. 协议读取 accountscenter.meta.com 的 fb_dtsg / lsd；
    3. 调 Accounts Center GraphQL useFXSettingsTwoFactorGenerateTOTPKeyMutation 生成 TOTP key；
    4. 本地按 RFC 6238 计算验证码，调 useFXSettingsTwoFactorEnableTOTPMutation 开启 2FA。

在 Roxy 模式下，bootstrap 通过浏览器顶层表单提交，GraphQL 在 accountscenter 页面上下文内
用 fetch 执行（复用 Roxy 浏览器的 Cookie/指纹/代理）；纯 HTTP 模式下直接用 curl_cffi 会话。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import struct
import time
import uuid
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode, urljoin, urlsplit

from .client import BASE, HEADERS_HTML, MuseError

TWOFA_URL = "https://accountscenter.meta.com/password_and_security/two_factor"
GRAPHQL_URL = "https://accountscenter.meta.com/api/graphql/"
BOOTSTRAP_URL = "https://auth.meta.com/hatch/session/bootstrap/"
# 只需要 muse.ai 同源文档建立 Cookie/上下文时，用轻量文本页代替整页首页加载。
LIGHTWEIGHT_ORIGIN_URL = BASE + "/robots.txt"

Q_GENERATE_NAME = "useFXSettingsTwoFactorGenerateTOTPKeyMutation"
Q_GENERATE_DOC = "9837172312995248"
Q_ENABLE_NAME = "useFXSettingsTwoFactorEnableTOTPMutation"
Q_ENABLE_DOC = "29164158613231327"

_REDIRECT_CODES = (301, 302, 303, 307, 308)


def normalize_secret(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    value = re.sub(r"[\s-]+", "", text.strip().strip("'\"")).upper()
    if re.fullmatch(r"[A-Z2-7]{16,64}", value):
        return value
    return ""


def totp_now(secret: str, for_time: float | None = None, step: int = 30, digits: int = 6) -> str:
    """按 RFC 6238 生成 TOTP，兼容 Meta 的 80-bit 短 Base32 密钥。"""
    s = normalize_secret(secret) or str(secret or "").strip().strip("'\"").replace(" ", "").upper()
    pad = (-len(s)) % 8
    key = base64.b32decode(s + "=" * pad)
    counter = int(for_time if for_time is not None else time.time()) // step
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def _parse_json(text: str) -> dict:
    raw = str(text or "").strip()
    if raw.startswith("for (;;);"):
        raw = raw[len("for (;;);"):].strip()
    try:
        return json.loads(raw)
    except Exception:
        return {"_raw": raw[:300]}


def _extract_tokens(html: str) -> tuple[str, str]:
    text = str(html or "")
    m = re.search(r'DTSG(?:InitialData|InitData)",\[\],\{"token":"([^"]+)"', text)
    dtsg = m.group(1) if m else ""
    if not dtsg:
        m = re.search(r'"tokenName":"fb_dtsg","token":"([^"]+)"', text)
        dtsg = m.group(1) if m else ""
    m = re.search(r'LSD",\[\],\{"token":"([^"]+)"\}', text)
    lsd = m.group(1) if m else ""
    if not dtsg or not lsd:
        raise MuseError("Accounts Center 页面未找到 fb_dtsg/lsd")
    return dtsg, lsd


def _graphql_body(name: str, doc_id: str, input_obj: dict, dtsg: str, lsd: str) -> dict:
    return {
        "av": "0",
        "__user": "0",
        "__a": "1",
        "fb_dtsg": dtsg,
        "lsd": lsd,
        "fb_api_caller_class": "RelayModern",
        "fb_api_req_friendly_name": name,
        "doc_id": doc_id,
        "variables": json.dumps({"input": input_obj}, separators=(",", ":")),
    }


def _base_input(account_id: str) -> dict:
    return {
        "actor_id": account_id,
        "account_id": account_id,
        "account_type": "FACEBOOK",
        "device_id": "device_id_fetch_datr",
        "fdid": "device_id_fetch_datr",
    }


def _server_time_from_header(value) -> float:
    try:
        dt = parsedate_to_datetime(str(value))
        return dt.timestamp()
    except Exception:
        return time.time()


def _error_summary(resp_json: dict) -> str:
    errors = resp_json.get("errors") or []
    if errors and isinstance(errors, list):
        e = errors[0] or {}
        return str(e.get("summary") or e.get("description") or e.get("message") or "")
    return str(resp_json.get("errorSummary") or resp_json.get("error") or "")


def _extract_gen_secret(resp_json: dict) -> str:
    payload = (resp_json.get("data") or {}).get("xfb_two_factor_generate_totp_key") or {}
    if not payload.get("success"):
        msg = payload.get("error_message") or _error_summary(resp_json) or "generate TOTP key failed"
        raise MuseError(str(msg))
    secret = normalize_secret(((payload.get("totp_key") or {}).get("key_text") or "").replace(" ", ""))
    if not secret:
        raise MuseError("generate TOTP key 未返回 key_text")
    return secret


def _extract_enable_ok(resp_json: dict) -> tuple[bool, str]:
    payload = (resp_json.get("data") or {}).get("xfb_two_factor_enable_totp") or {}
    if payload.get("success"):
        return True, ""
    return False, str(payload.get("error_message") or _error_summary(resp_json) or "enable TOTP failed")


# ---------------- 纯 HTTP 模式 ----------------

def _bootstrap_http(client, frl_token: str) -> None:
    s = client.s
    fp = client.fp
    headers = client._h(HEADERS_HTML, {"sec-fetch-site": "cross-site"})
    headers.update({
        "content-type": "application/x-www-form-urlencoded",
        "origin": BASE,
        "referer": BASE + "/",
        "cache-control": "max-age=0",
    })
    url = BOOTSTRAP_URL
    r = s.post(url, impersonate=fp, headers=headers, data=urlencode({"frl_access_token": frl_token}), allow_redirects=False)
    hops = 0
    while r.status_code in _REDIRECT_CODES and hops < 8:
        hops += 1
        loc = r.headers.get("location") or r.headers.get("Location") or ""
        if not loc:
            break
        url = urljoin(url, loc)
        r = s.get(url, impersonate=fp,
                  headers=client._h(HEADERS_HTML, {"sec-fetch-site": "cross-site"}),
                  allow_redirects=False)
    if r.status_code != 200:
        raise MuseError(f"Meta session bootstrap 失败 {r.status_code}")


def _graphql_http(client, name: str, doc_id: str, input_obj: dict, dtsg: str, lsd: str) -> tuple[dict, float]:
    data = _graphql_body(name, doc_id, input_obj, dtsg, lsd)
    headers = client._h({
        "accept": "*/*",
        "content-type": "application/x-www-form-urlencoded",
        "origin": "https://accountscenter.meta.com",
        "referer": TWOFA_URL,
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
    }, {"x-fb-lsd": lsd, "x-fb-friendly-name": name})
    r = client.s.post(GRAPHQL_URL, impersonate=client.fp, headers=headers, data=data)
    if r.status_code != 200:
        raise MuseError(f"{name} HTTP {r.status_code}")
    server_ts = _server_time_from_header(r.headers.get("date") or r.headers.get("Date"))
    return _parse_json(r.text), server_ts


def _enable_http(client, frl_token: str, account_id: str) -> str:
    _bootstrap_http(client, frl_token)
    r_page = client.s.get(TWOFA_URL, impersonate=client.fp,
                          headers=client._h(HEADERS_HTML, {"sec-fetch-site": "same-origin"}))
    if r_page.status_code != 200:
        raise MuseError(f"Accounts Center 页面 HTTP {r_page.status_code}")
    dtsg, lsd = _extract_tokens(r_page.text)

    gen, gen_ts = _graphql_http(
        client, Q_GENERATE_NAME, Q_GENERATE_DOC,
        {**_base_input(account_id), "client_mutation_id": str(uuid.uuid4())},
        dtsg, lsd,
    )
    secret = _extract_gen_secret(gen)

    for attempt in range(2):
        code = totp_now(secret, gen_ts if attempt == 0 else time.time())
        res, _ = _graphql_http(
            client, Q_ENABLE_NAME, Q_ENABLE_DOC,
            {**_base_input(account_id), "client_mutation_id": str(uuid.uuid4()), "verification_code": code},
            dtsg, lsd,
        )
        ok, err = _extract_enable_ok(res)
        if ok:
            return secret
        if attempt == 0:
            time.sleep(1.5)
            continue
        raise MuseError(err)
    raise MuseError("enable TOTP failed")


# ---------------- Roxy 浏览器模式（仅协议请求，不点击 DOM） ----------------

_BROWSER_FORM_JS = """
var f = document.createElement('form');
f.method = 'POST';
f.action = arguments[0];
f.style.display = 'none';
var i = document.createElement('input');
i.type = 'hidden'; i.name = 'frl_access_token'; i.value = arguments[1];
f.appendChild(i); document.body.appendChild(f); f.submit();
return true;
"""

_BROWSER_GQL_JS = """
const cb = arguments[arguments.length - 1];
const url = arguments[0];
const body = arguments[1];
const headers = arguments[2] || {};
fetch(url, {method: 'POST', headers: headers, body: body, credentials: 'include', cache: 'no-store'})
  .then(async (r) => {
    const text = await r.text();
    cb({status: r.status, text: text, date: r.headers.get('date') || ''});
  })
  .catch((e) => cb({error: String((e && e.message) || e)}));
"""


def _bootstrap_browser(driver, frl_token: str) -> None:
    try:
        host = urlsplit(str(driver.current_url or "")).hostname or ""
    except Exception:
        host = ""
    if host not in ("muse.ai", "www.muse.ai"):
        driver.get(LIGHTWEIGHT_ORIGIN_URL)
    driver.execute_script(_BROWSER_FORM_JS, BOOTSTRAP_URL, frl_token)
    deadline = time.time() + 45
    while time.time() < deadline:
        try:
            u = str(driver.current_url or "")
            if u.startswith("https://muse.ai"):
                state = driver.execute_script("return document.readyState")
                if state == "complete":
                    return
        except Exception:
            pass
        time.sleep(0.5)
    raise MuseError("Meta session bootstrap 重定向超时")


def _graphql_browser(driver, name: str, doc_id: str, input_obj: dict, dtsg: str, lsd: str) -> tuple[dict, float]:
    data = _graphql_body(name, doc_id, input_obj, dtsg, lsd)
    headers = {
        "accept": "*/*",
        "content-type": "application/x-www-form-urlencoded",
        "origin": "https://accountscenter.meta.com",
        "referer": TWOFA_URL,
        "sec-fetch-site": "same-origin",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
        "x-fb-lsd": lsd,
        "x-fb-friendly-name": name,
    }
    result = driver.execute_async_script(_BROWSER_GQL_JS, GRAPHQL_URL, urlencode(data), headers)
    if not isinstance(result, dict) or result.get("error"):
        raise MuseError(f"浏览器 fetch {name} 失败: {(result or {}).get('error') if isinstance(result, dict) else result}")
    if int(result.get("status") or 0) != 200:
        raise MuseError(f"{name} HTTP {result.get('status')}")
    server_ts = _server_time_from_header(result.get("date"))
    return _parse_json(result.get("text") or ""), server_ts


def _enable_browser(client, driver, frl_token: str, account_id: str) -> str:
    _bootstrap_browser(driver, frl_token)
    driver.get(TWOFA_URL)
    dtsg, lsd = _extract_tokens(driver.page_source or "")

    gen, gen_ts = _graphql_browser(
        driver, Q_GENERATE_NAME, Q_GENERATE_DOC,
        {**_base_input(account_id), "client_mutation_id": str(uuid.uuid4())},
        dtsg, lsd,
    )
    secret = _extract_gen_secret(gen)

    for attempt in range(2):
        code = totp_now(secret, gen_ts if attempt == 0 else time.time())
        res, _ = _graphql_browser(
            driver, Q_ENABLE_NAME, Q_ENABLE_DOC,
            {**_base_input(account_id), "client_mutation_id": str(uuid.uuid4()), "verification_code": code},
            dtsg, lsd,
        )
        ok, err = _extract_enable_ok(res)
        if ok:
            return secret
        if attempt == 0:
            time.sleep(1.5)
            continue
        raise MuseError(err)
    raise MuseError("enable TOTP failed")


# ---------------- 对外接口 ----------------

def enable_totp(client, frl_token: str, account_id: str) -> str:
    """用协议开启当前账号的 Meta TOTP 2FA，成功返回 Base32 secret。"""
    frl_token = str(frl_token or "").strip()
    account_id = str(account_id or "").strip()
    if not frl_token or not account_id:
        raise MuseError("缺少 frl_access_token 或 frl_account_id")
    adapter = getattr(client.s, "adapter", None)
    driver = getattr(adapter, "driver", None)
    try:
        if driver is not None:
            return _enable_browser(client, driver, frl_token, account_id)
        return _enable_http(client, frl_token, account_id)
    finally:
        if driver is not None:
            try:
                driver.get(LIGHTWEIGHT_ORIGIN_URL)
            except Exception:
                pass
            try:
                client.s.refresh_cookies()
            except Exception:
                pass


def protocol_login(client, email: str, password: str, get_code=None, totp_secret: str = ""):
    """协议密码登录：restart -> send-otp -> confirm-password（可选 TOTP 2FA）。

    密码登录不需要邮箱验证码（send-otp 返回 password_login_available=true 即可）。
    账号已开启 2FA 时，confirm-password 返回 registration_state=two_factor_required，
    传入 totp_secret 后自动调 /api/auth/native/two-factor 完成登录，并 bootstrap Meta 会话。
    """
    client.restart()
    client.send_otp(email)
    data = client.confirm_password(password)
    if data.get("two_factor_required") or data.get("registration_state") == "two_factor_required":
        if not totp_secret:
            raise MuseError("账号已开启 2FA，需要提供 totp_secret")
        methods = [m for m in (data.get("two_factor_methods") or [])
                   if isinstance(m, dict) and m.get("method_type") == "TOTP" and m.get("method_id")]
        if not methods:
            raise MuseError("未找到可用的 TOTP 2FA 方式")
        data = client.confirm_two_factor(methods[0]["method_id"], totp_now(totp_secret))
        token = ((data.get("auth_meta_session") or {}).get("frl_access_token") or "")
        if token:
            _bootstrap_http(client, token)
    return data
