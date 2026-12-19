"""
muse.ai 全自动注册 + 隔离 Profile 持久化 + muse2api 契约 v2 同步

特点：
1. 一号一独立 Profile + 一号一固定长 TTL Sticky 住宅代理（默认 43200 分钟 = 30 天），
   跑完自动清理临时运行目录。
2. 完整 Profile（Cookie、指纹快照、代理参数、出口 IP、姓名生日、邀请码）自动落盘到 SQLite 数据库，随时恢复。
3. 注册成功后立即把卡密（邮箱-密码-2fa）写入云端数据库，并按契约 v2 字段（profile_id / exit_ip /
   fingerprint / proxy_session_id 等，经 GET /admin/meta 能力协商）同步到 muse2api。
   客户端导入时不调用 keepalive；服务端后台保活循环会自动接管（导入唤醒约 ≤60s，最迟 1 个周期，默认 900s）。
4. 邀请码默认不同步（muse2api_fill_invite=false）：仅当服务端声明 capabilities.invite_sync=true
   且显式开启时，才调用 POST /admin/accounts/{aid}/invite-sync；旧服务端（无 /admin/meta）保留原行为。

运行前请填写 config.json（见 config.example.json）。
"""

import json
import os
import secrets
import string
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from musepy import caa, catchmail, cdkmail, falco, luckmail, luckmail_outlook, meta_2fa, muse_pwd, neon_db, tempmaillol, tempmail, throwawaymail
from musepy.client import MuseClient, MuseError
from musepy.muse2api_sync import Muse2ApiSync, Muse2ApiSyncError
from musepy.profiles import IsolatedProfileContext, ProfileStore, build_fingerprint
from musepy.proxy_pool import StickyProxyProvider, probe_exit_ip
from musepy.roxy_client import RoxyBrowserClient, RoxyError, proxy_url_to_roxy_info
from musepy.roxy_session import RoxySession, restore_roxy_session  # noqa: F401


def load_config(path="config.json"):
    if not os.path.exists(path):
        raise SystemExit(f"缺少配置文件 {path}，请从 config.example.json 复制并填写")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def gen_password(length=14):
    """生成 Meta/Muse 账号密码：大小写字母 + 数字 + 少量符号。"""
    upper = string.ascii_uppercase
    lower = string.ascii_lowercase
    digits = string.digits
    symbols = "!@#%^&*"
    pool = upper + lower + digits + symbols
    chars = [
        secrets.choice(upper),
        secrets.choice(lower),
        secrets.choice(digits),
        secrets.choice(symbols),
    ]
    chars += [secrets.choice(pool) for _ in range(max(0, int(length) - len(chars)))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def build_mail_client(cfg, proxy=None):
    """根据配置或环境变量构造邮箱客户端，返回 (provider, client)。"""
    cdk_key = (cfg.get("cdk_identity_key") or os.environ.get("CDK_IDENTITY_KEY") or "").strip()
    api_key = (cfg.get("tempmail_api_key") or os.environ.get("TEMPMAIL_API_KEY") or "").strip()
    lol_key = (cfg.get("tempmaillol_api_key") or os.environ.get("TEMPMAIL_LOL_API_KEY") or "").strip()
    lol_base = (cfg.get("tempmaillol_base_url") or os.environ.get("TEMPMAIL_LOL_BASE_URL") or tempmaillol.BASE).strip()
    luck_key = (cfg.get("luckmail_api_key") or os.environ.get("LUCKMAIL_API_KEY") or "").strip()
    wanted = (cfg.get("email_provider") or os.environ.get("EMAIL_PROVIDER") or "").strip().lower()

    def _cdk():
        client = cdkmail.CdkMail(
            cdk_key,
            category=cfg.get("cdk_category") or os.environ.get("CDK_CATEGORY") or "mixed",
            base_url=cfg.get("cdk_base_url") or os.environ.get("CDK_BASE_URL") or cdkmail.BASE,
            alias_filter=cfg.get("cdk_alias_filter") or None,
            use_split=bool(cfg.get("cdk_use_split", False)),
            proxy=proxy,
        )
        return "cdk", client

    def _lol():
        return "tempmaillol", tempmaillol.TempMailLol(lol_key, base_url=lol_base, proxy=proxy)

    def _tempmail():
        return "tempmail", tempmail.TempMail(api_key, proxy=proxy)

    def _catchmail():
        return "catchmail", catchmail.Catchmail()

    def _throwawaymail():
        return "throwawaymail", throwawaymail.ThrowawayMail()

    luck_secret = (cfg.get("luckmail_api_secret") or os.environ.get("LUCKMAIL_API_SECRET") or "").strip()
    luck_base = cfg.get("luckmail_base_url") or os.environ.get("LUCKMAIL_BASE_URL") or luckmail.BASE
    luck_specified = cfg.get("luckmail_specified_email") or os.environ.get("LUCKMAIL_SPECIFIED_EMAIL") or ""
    luck_domain = cfg.get("luckmail_domain") or os.environ.get("LUCKMAIL_DOMAIN") or ""

    def _luckmail(mode="order", provider_name="luckmail"):
        client = luckmail.LuckMail(
            api_key=luck_key,
            api_secret=luck_secret,
            base_url=luck_base,
            project_code=cfg.get("luckmail_project_code") or os.environ.get("LUCKMAIL_PROJECT_CODE") or "muse",
            mode=mode,
            email_type=cfg.get("luckmail_email_type") or os.environ.get("LUCKMAIL_EMAIL_TYPE") or "ms_graph",
            domain=luck_domain,
            specified_email=luck_specified,
        )
        return provider_name, client

    def _luckmail_outlook():
        return "luckmail_outlook", luckmail_outlook.LuckMailOutlook(
            api_key=luck_key,
            api_secret=luck_secret,
            base_url=luck_base,
            specified_email=luck_specified,
            domain=luck_domain,
        )

    if wanted in ("tempmaillol", "tempmail.lol", "tempmail_lol", "lol"):
        return _lol()
    if wanted == "cdk":
        return _cdk()
    if wanted == "tempmail":
        return _tempmail()
    if wanted in ("catchmail", "catch_mail"):
        return _catchmail()
    if wanted in ("throwawaymail", "throwaway"):
        return _throwawaymail()
    if wanted in ("luckmail", "luckyous", "luckmail_order"):
        mode = (cfg.get("luckmail_mode") or os.environ.get("LUCKMAIL_MODE") or "order").strip().lower()
        if mode in ("purchase", "buy", "email", "mailbox"):
            return _luckmail("purchase", "luckmail_purchase")
        return _luckmail("order", "luckmail")
    if wanted in ("luckmail_purchase", "luckmail_buy", "luckmail_mailbox"):
        return _luckmail("purchase", "luckmail_purchase")
    if wanted in ("luckmail_outlook", "luckmail_private", "outlook"):
        return _luckmail_outlook()

    if luck_key and wanted in ("", "auto"):
        return _luckmail("order", "luckmail")
    if lol_key:
        return _lol()
    if cdk_key:
        return _cdk()
    if api_key:
        return _tempmail()
    if not wanted:
        return _catchmail()

    raise SystemExit(
        "缺少临时邮箱 API Key：请在 config.json 填 tempmaillol_api_key（tempmail.lol，"
        "免费账号 https://tempmail.lol/account ）、tempmail_api_key（chat-tempmail.com）、"
        "cdk_identity_key（cdk.veilimage.com）或 luckmail_api_key（mails.luckyous.com），"
        "也可设环境变量 TEMPMAIL_LOL_API_KEY / TEMPMAIL_API_KEY / CDK_IDENTITY_KEY / LUCKMAIL_API_KEY。"
    )


def _set_stage(state, stage: str) -> None:
    if state is not None:
        state["stage"] = stage


def _set_state(state, **kv) -> None:
    """把进度/账号信息回传给批量调度层（供 run_report.json 汇总）。"""
    if state is not None:
        state.update(kv)


def _sync_profile_to_muse2api(cfg, profile, cookies, cookies_exp, invite_max_uses,
                              syncer_cls=Muse2ApiSync):
    """把已注册 Profile 同步到 muse2api（契约 v2）；返回 (ok: bool, info: dict)。

    失败隔离：内部捕获所有 Exception，不向外抛出；失败信息记录到
    profile.extra["muse2api_sync_error"]，保证调用方后续的 profile_store.save(profile)
    与 Neon 写入不被打断。成功时写回 profile.muse2api_account_id。
    info 字段：account_id / deduped / invite / invite_error / invite_skipped /
    invite_skipped_reason / error / skipped / res。
    """
    info: dict = {
        "account_id": "",
        "deduped": False,
        "invite": None,
        "invite_error": None,
        "invite_skipped": False,
        "invite_skipped_reason": "",
        "error": "",
        "skipped": False,
        "res": None,
    }
    muse2api_url = (cfg.get("muse2api_url") or os.environ.get("MUSE2API_URL") or "").strip()
    if not (muse2api_url and cookies.get("hatch_sess")):
        info["skipped"] = True
        return False, info
    muse2api_key = (cfg.get("muse2api_key") or os.environ.get("MUSE2API_KEY") or "").strip()
    sync_proxy = profile.proxy_dict if cfg.get("sync_proxy_to_muse2api", True) else None

    syncer = None
    try:
        syncer = syncer_cls(muse2api_url, api_key=muse2api_key)
        sync_res = syncer.sync_account(
            label=profile.email or "",
            cookies=cookies,
            cookies_exp=cookies_exp,
            proxy=sync_proxy,
            registered_at=profile.created_at,
            own_invite_code=profile.own_invite_code,
            profile_id=profile.profile_id,
            trigger_keepalive=False,
            fill_invite=bool(cfg.get("muse2api_fill_invite", False)),
            invite_max_count=invite_max_uses,
            exit_ip=profile.exit_ip,
            proxy_country=profile.proxy_country,
            proxy_session_id=profile.proxy_session_id,
            fingerprint=profile.fingerprint,
        )
        aid = str((sync_res or {}).get("account_id") or "")
        if not aid:
            raise Muse2ApiSyncError(f"muse2api 未返回有效 account_id: {str(sync_res)[:200]}")
        profile.muse2api_account_id = aid
        profile.extra.pop("muse2api_sync_error", None)
        inv = sync_res.get("invite") or {}
        if sync_res.get("invite_error"):
            inv_txt = f"失败({sync_res['invite_error']})"
        elif sync_res.get("invite_skipped"):
            reason = sync_res.get("invite_skipped_reason") or ""
            if reason == "unsupported":
                inv_txt = "跳过（服务端不支持）"
            elif reason == "disabled":
                inv_txt = "跳过（未启用 muse2api_fill_invite）"
            else:
                inv_txt = "跳过"
        elif inv:
            inv_txt = (f"用户码兑换={inv.get('redeemed', 0)} "
                       f"自己账号拉满={inv.get('auto_filled', 0)}")
        else:
            inv_txt = "无"
        deduped = bool(sync_res.get("deduped"))
        info.update({
            "account_id": aid,
            "deduped": deduped,
            "invite": sync_res.get("invite"),
            "invite_error": sync_res.get("invite_error"),
            "invite_skipped": bool(sync_res.get("invite_skipped")),
            "invite_skipped_reason": sync_res.get("invite_skipped_reason") or "",
            "res": sync_res,
        })
        print(f"[11] 已同步到 muse2api: id={aid} deduped={'true' if deduped else 'false'} "
              f"exit_ip={profile.exit_ip or '-'} 邀请码：{inv_txt} "
              f"（客户端导入时不调用 keepalive；服务端后台保活循环会自动接管）")
        return True, info
    except Muse2ApiSyncError as se:
        info["error"] = str(se)
        profile.extra["muse2api_sync_error"] = str(se)[:300]
        print(f"[11] 同步到 muse2api 失败（Profile 仍已本地保存）: {se}")
        return False, info
    except Exception as e:  # noqa: BLE001 - 任何异常都不阻断 Profile 落库
        info["error"] = f"{type(e).__name__}: {e}"
        profile.extra["muse2api_sync_error"] = info["error"][:300]
        print(f"[11] 同步到 muse2api 异常（Profile 仍已本地保存）: {info['error']}")
        return False, info
    finally:
        if syncer is not None:
            try:
                syncer.close()
            except Exception as e:  # noqa: BLE001
                print(f"[11] 关闭 muse2api 同步客户端失败: {e}")


def main(cfg=None, *, proxy_alloc=None, state=None):
    if cfg is None:
        cfg = load_config()
    _set_stage(state, "init")
    neon_db.configure(cfg)
    driver_mode = (cfg.get("registration_driver") or os.environ.get("REGISTRATION_DRIVER") or "roxy").strip().lower()
    if driver_mode not in ("roxy", "protocol"):
        raise SystemExit(f"不支持的 registration_driver: {driver_mode}（可选 roxy / protocol）")
    invite_code = (cfg.get("invite_code") or "").strip()
    expiry = int(cfg.get("tempmail_expiry", tempmail.EXPIRY_1H))
    poll_timeout = int(cfg.get("otp_timeout", 180))
    mail_domain = cfg.get("tempmail_domain") or None
    proxy_provider = StickyProxyProvider.from_config(cfg)
    profile_store = ProfileStore(cfg.get("profile_db_path") or "data/profiles.sqlite3")
    # 已用过的 proxy_session_id 集合：新账号分配 Sticky Session 时避让，避免换号复用同一出口
    try:
        used_sessions = profile_store.used_proxy_session_ids()
    except Exception as e:  # noqa: BLE001
        used_sessions = set()
        print(f"[0] 读取已用 proxy_session_id 失败（忽略）: {e}")

    profile = None
    with IsolatedProfileContext(
        proxy_provider=proxy_provider,
        country=cfg.get("proxy_country") or "jp",
        lang=cfg.get("lang") or None,
        impersonate=cfg.get("impersonate") or None,
        first_name=cfg.get("first_name") or "",
        last_name=cfg.get("last_name") or "",
        date_of_birth=cfg.get("date_of_birth") or "",
        proxy_alloc=proxy_alloc,
        avoid_sessions=used_sessions,
    ) as pctx:
        profile = pctx.profile
        profile.driver = driver_mode
        _set_state(state, profile_id=profile.profile_id)
        proxy = pctx.proxy_alloc.url if pctx.proxy_alloc else None
        print(f"[0] 隔离 Profile = {profile.profile_id}  fp={profile.impersonate}  "
              f"lang={profile.lang}  driver={driver_mode}  temp={pctx.temp_dir}")
        if pctx.proxy_alloc:
            print(f"    独立 Sticky 代理 ({pctx.proxy_alloc.provider}/{pctx.proxy_alloc.country}, "
                  f"sid={pctx.proxy_alloc.session_id}, ttl={pctx.proxy_alloc.ttl_minutes}m) = "
                  f"{pctx.proxy_alloc.masked_url()}")

        provider, tm = build_mail_client(cfg, proxy=proxy)
        c = None
        roxy_session = None
        profile_saved = False

        try:
            # ---- 1. 生成临时邮箱 ----
            if provider == "cdk":
                print("[1] 提取临时邮箱 (cdk.veilimage.com /api/v1/open/claim)")
                request_id = f"muse-{uuid.uuid4().hex[:16]}"
                box = tm.create(request_id=request_id)
                email = box["email"]
                print(f"    邮箱 = {email}")
                print(f"    收件 API = {box['id']}")
                if box.get("split_email") and box["split_email"] != email:
                    print(f"    分裂邮箱 = {box['split_email']}")
                if box.get("order_id") is not None:
                    print(f"    订单 = {box['order_id']}  扣费 = {box.get('charged')}  余额 = {box.get('remaining_balance')}")
            elif provider == "tempmaillol":
                print("[1] 创建临时邮箱 (tempmail.lol)")
                box = tm.create(domain=mail_domain or None)
                email = box["email"]
                print(f"    邮箱 = {email}")
                print(f"    收件 token = {box['id']}")
            elif provider == "catchmail":
                print("[1] 创建临时邮箱 (catchmail.io)")
                box = tm.create(domain=mail_domain or None)
                email = box["email"]
                print(f"    邮箱 = {email}")
            elif provider == "throwawaymail":
                print("[1] 创建临时邮箱 (throwawaymail.app)")
                box = tm.create()
                email = box["email"]
                print(f"    邮箱 = {email}")
            elif provider == "luckmail_outlook":
                print("[1] 从 LuckMail 私有邮箱池选择 Outlook 邮箱 (Microsoft Graph 直连收码)")
                box = tm.create(domain=mail_domain or None)
                email = box["email"]
                print(f"    邮箱 = {email}（自有 Outlook，未购买邮箱）")
            elif provider in ("luckmail", "luckmail_purchase"):
                if provider == "luckmail_purchase":
                    print("[1] 购买 LuckMail 邮箱 (mails.luckyous.com / Mode B)")
                else:
                    print("[1] 创建 LuckMail 接码订单 (mails.luckyous.com / Mode A)")
                box = tm.create(domain=mail_domain or None)
                email = box["email"]
                print(f"    邮箱 = {email}")
                print(f"    项目 = {box.get('project') or tm.project_code}")
                if box.get("specified_email"):
                    print(f"    指定私有邮箱 = {box['specified_email']}")
                if box.get("order_no"):
                    print(f"    订单号 = {box['order_no']}  单价 = {box.get('price')}")
                if box.get("token") and provider == "luckmail_purchase":
                    print(f"    收件 token = {box['token']}  费用 = {box.get('price')}  余额 = {box.get('balance_after')}")
            else:
                print("[1] 创建临时邮箱 (chat-tempmail.com)")
                box = tm.create(domain=mail_domain, expiry=expiry)
                email = box["email"]
                print(f"    邮箱 = {email}")
                print(f"    在线收件箱: https://chat-tempmail.com  (邮箱 id: {box['id']})")

            profile.email = email
            _set_state(state, email=email)
            mailbox_extra = {"provider": provider, "email": email}
            if provider == "tempmaillol":
                mailbox_extra.update({
                    "token": box.get("token") or box.get("id") or "",
                    "id": box.get("id") or box.get("token") or "",
                })
            elif provider == "cdk":
                mailbox_extra.update({"id": box.get("id") or "", "code_url": box.get("code_url") or "", "token": box.get("id") or ""})
            elif provider in ("luckmail", "luckmail_purchase"):
                mailbox_extra.update({
                    "id": box.get("id") or "",
                    "token": box.get("token") or "",
                    "order_no": box.get("order_no") or "",
                    "mode": box.get("mode") or "",
                    "project": box.get("project") or tm.project_code,
                })
            elif provider == "luckmail_outlook":
                mailbox_extra.update({"id": box.get("id") or "", "token": "", "source": "luckmail_private_outlook"})
            else:
                mailbox_extra.update({"id": box.get("id") or "", "token": box.get("id") or ""})
            since_ms = int(time.time() * 1000)

            # ---- 2. 准备环境：Roxy 浏览器（协议 fetch）或纯 HTTP ----
            if driver_mode == "roxy":
                roxy = RoxyBrowserClient.from_config(cfg)
                roxy_session = RoxySession(roxy, keep_profile=bool(cfg.get("roxy_keep_profile", True)))
                proxy_info = proxy_url_to_roxy_info(proxy, roxy.cfg.proxy_check_channel) if proxy else None
                profile.roxy_os = roxy.pick_os()
                profile.roxy_profile_name = roxy.random_profile_name(f"muse-{profile.profile_id[:6]}")
                profile.roxy_proxy_info = proxy_info or {}
                profile.roxy_workspace_id = roxy.cfg.workspace_id
                profile.browser_status = "provisioning"
                print("[2] 创建 Roxy 环境 (API /browser/create)")
                roxy_profile_id = roxy_session.create(
                    name=profile.roxy_profile_name,
                    os_name=profile.roxy_os,
                    proxy_info=proxy_info,
                    proxy_url=proxy or "",
                )
                profile.roxy_profile_id = roxy_profile_id
                profile_store.save(profile)
                print(f"    Roxy profile_id = {roxy_profile_id}  os={profile.roxy_os}")

                open_result = roxy_session.open()
                profile.browser_status = "open"
                profile.last_opened_at = int(time.time())
                print("[2] 打开 Roxy 环境并挂接浏览器")
                transport = roxy_session.attach()
                profile_store.save(profile)
                c = MuseClient(
                    lang=profile.lang,
                    waterfall_id=profile.waterfall_id,
                    session=transport,
                )
            else:
                c = MuseClient(
                    proxy=proxy,
                    impersonate=profile.impersonate,
                    lang=profile.lang,
                    waterfall_id=profile.waterfall_id,
                )

            twofa_test_email = (cfg.get("twofa_test_email") or os.environ.get("TWOFA_TEST_EMAIL") or "").strip()
            twofa_test_password = (cfg.get("twofa_test_password") or os.environ.get("TWOFA_TEST_PASSWORD") or "").strip()
            if twofa_test_email and twofa_test_password:
                # 单账号 2FA 测试模式不是正式注册：不让 finally 的兜底保存落一条空 Profile
                profile_saved = True
                print(f"[twofa-test] 协议密码登录并开启 2FA: {twofa_test_email}")
                try:
                    meta_2fa.protocol_login(c, twofa_test_email, twofa_test_password)
                    ms = c.meta_session or {}
                    tsec = meta_2fa.enable_totp(c, ms.get("frl_access_token"), ms.get("frl_account_id") or c.account_id)
                    print(f"[twofa-test] 协议开启成功 secret_len={len(tsec or '')}", flush=True)
                    if neon_db.save_account_card_to_neon(
                        twofa_test_email, twofa_test_password, tsec, config=cfg
                    ):
                        print("[twofa-test] 已按卡密格式写入云端数据库", flush=True)
                    else:
                        print("[twofa-test] 未配置云端数据库，跳过保存", flush=True)
                    raise SystemExit(0)
                except Exception as te:
                    print(f"[twofa-test] 失败: {te}", flush=True)
                    raise SystemExit(1)

            print("[2] 打开首页 / 重启注册流程")
            _set_stage(state, "pre_send")
            c.open_home()
            c.restart()

            # ---- 可选的漏斗埋点 ----
            funnel = caa.Caa(c.fp, c.lang, waterfall_id=c.waterfall_id)
            if cfg.get("send_caa", True):
                funnel.page_shown(c.s)
                time.sleep(2)
                funnel.focus(c.s)
                time.sleep(0.5)
                funnel.continue_clicked(c.s)
                funnel.registration_start(c.s)

            if hasattr(c.s, "cookies"):
                try:
                    c.s.cookies.refresh()
                    ck = {x.name: x.value for x in c.s.cookies.jar}
                    print(f"    debug csrf_len={len(c.csrf or '')} cookie_names={sorted(ck)}", flush=True)
                    print(f"    debug csrf_cookie={ck.get('hatch_native_auth_csrf', '')[:60]!r} "
                          f"csrf_tok={(c.csrf or '')[:60]!r}", flush=True)
                except Exception as e:
                    print(f"    debug cookies failed: {e}", flush=True)
            print("[3] 发送验证码", flush=True)
            _set_stage(state, "send_otp")
            for otp_attempt in range(3):
                try:
                    c.send_otp(email)
                    if state is not None:
                        state["otp_sent"] = True
                    break
                except MuseError as se:
                    if "csrfFailed" not in str(se) or otp_attempt == 2:
                        raise
                    print(f"    csrfFailed，刷新页面与 csrf 后重试 ({otp_attempt + 1}/2)", flush=True)
                    time.sleep(1.5)
                    c.open_home()
                    c.restart()

            _set_stage(state, "wait_otp")
            print("[4] 等待验证码邮件 (自动收取)")
            try:
                if provider == "cdk":
                    code, msg = tm.wait_otp(
                        box["id"],
                        timeout=poll_timeout,
                        sender_contains=cfg.get("otp_sender_contains") or None,
                        subject_contains=cfg.get("otp_subject_contains") or None,
                    )
                else:
                    code, msg = tm.wait_otp(
                        box["id"],
                        timeout=poll_timeout,
                        sender_contains=cfg.get("otp_sender_contains"),
                        subject_contains=cfg.get("otp_subject_contains"),
                        since_ms=since_ms,
                    )
            except (tempmail.TempMailError, tempmaillol.TempMailLolError, cdkmail.CdkMailError, catchmail.CatchmailError, throwawaymail.ThrowawayMailError, luckmail.LuckMailError, luckmail_outlook.LuckMailOutlookError) as e:
                print(f"    失败: {e}")
                if provider == "cdk":
                    print("    提示: 可手动请求收件 API 查看该邮箱")
                elif provider == "tempmaillol":
                    print("    提示: 可用收件 token 调用 GET https://api.tempmail.lol/v2/inbox?token=... 手动查看")
                elif provider == "catchmail":
                    print(f"    提示: 可调用 https://api.catchmail.io/api/v1/mailbox?address={email} 手动查看邮箱")
                elif provider == "throwawaymail":
                    print("    提示: ThrowawayMail 收件箱 10 分钟自动销毁")
                elif provider in ("luckmail", "luckmail_purchase"):
                    print("    提示: 可登录 https://mails.luckyous.com 查看订单/已购邮箱邮件")
                elif provider == "luckmail_outlook":
                    print("    提示: 可登录 https://mails.luckyous.com 私有邮箱手动查看")
                else:
                    print("    提示: 可登录 https://chat-tempmail.com 手动查看该邮箱收件箱")
                raise
            print(f"    验证码 = {code}  (来源 {(msg.get('from_address') or msg.get('subject') or '').strip()})")

            if cfg.get("send_caa", True):
                funnel.otp_typed(c.s)

            print("[5] 校验验证码")
            _set_stage(state, "register")
            c.confirm_otp(code)

            first = profile.first_name
            last = profile.last_name
            dob = profile.date_of_birth

            if cfg.get("send_caa", True):
                funnel.otp_success(c.s)
                funnel.birthday_start(c.s)
                time.sleep(3)
                funnel.birthday_next(c.s)

            account_password = gen_password()
            encrypted_password = None
            pw_key = getattr(c, "password_encryption", None)
            if pw_key:
                try:
                    encrypted_password = muse_pwd.encrypt_password(
                        account_password, pw_key["keyId"], pw_key["publicKey"]
                    )
                    print("[6] 已用 password_encryption 公钥加密密码 (#PWD_BROWSER:5)", flush=True)
                except Exception as pe:
                    print(f"[6] 密码加密失败，本次不设置密码: {pe}", flush=True)
                    account_password = ""
            else:
                print("[6] 接口未返回 password_encryption 公钥，本次不设置密码", flush=True)
                account_password = ""
            profile.password = account_password
            print(f"[6] 完成注册  {last} {first}  {dob}")
            data = c.register_completion(dob, first, last, password=encrypted_password)
            uid = (data.get("auth_meta_session") or {}).get("frl_account_id")
            profile.account_id = str(uid or "")
            if account_password:
                profile.extra["password"] = account_password
            print(f"    account_id = {uid}")
            if account_password:
                print("    账号密码已随 register-completion 设置")

            if cfg.get("send_caa", True):
                funnel.create_success(c.s, uid)
                funnel.login_success(c.s, uid)

            # ---- falco 埋点（可选）----
            if cfg.get("send_falco", True):
                falco.send(c.s, c.fp, c.lang, str(uuid.uuid4()), [
                    falco.perf("https://muse.ai/"),
                    falco.interaction("https://muse.ai/", "page_load", "main_app", "page_load",
                                      device_locale=c.lang),
                ])

            print("[7] 激活会话（accept-tos）")
            for _ in range(2):
                r_tos = c.accept_tos()
                r_inv = c.invite()
                if r_inv.status_code == 200:
                    break
                print(f"    debug accept-tos {r_tos.status_code}: {r_tos.text[:200]}", flush=True)
                print(f"    debug invite {r_inv.status_code}: {r_inv.text[:200]}", flush=True)
                time.sleep(1.2)
            live = c.is_live()
            print(f"    invite = {'200 活号' if live else '401/403 无 hatch 权限'}")

            print("[8] 唤醒 VM")
            vm = c.wake_vm()
            print(f"    vm_id = {vm}")

            c.stateful_sharing()

            own_info = c.get_own_invite_info()
            invite_max_uses = own_info.get("max_uses")
            if own_info.get("code"):
                profile.own_invite_code = own_info["code"]
                print(f"    自身邀请码 = {profile.own_invite_code}")

            print(f"[9] 兑换邀请码  {invite_code or '(未指定固定码，同步后将立即使用邀请码名额)'}")
            if invite_code:
                ok, reason = c.redeem(invite_code)
                print(f"    redeem = {ok} / {reason}")
                if ok:
                    own = c.scratch_code()
                    if own:
                        profile.own_invite_code = own
                    after_info = c.get_own_invite_info()
                    if after_info.get("max_uses"):
                        invite_max_uses = after_info["max_uses"]
                    print(f"[10] 自己的邀请码 = {own} (max_uses={invite_max_uses})")
                else:
                    print("    失败原因映射: already_redeemed=本账号已用过码  "
                          "used_up=该码已达使用上限  invalid=码不存在")
            else:
                print("    跳过兑换")

            # ---- 10. 导出并保存完整 Profile 到数据库 ----
            cookies, cookies_exp = c.export_cookies()
            profile.cookies = cookies
            profile.cookies_exp = cookies_exp
            profile.status = "active" if live else "restricted"
            profile.extra = {"vm_id": vm, "live": live, "mailbox": mailbox_extra}
            if account_password:
                profile.extra["password"] = account_password
            profile.extra["invite_max_count"] = int(invite_max_uses or 3)
            snap_ua = ""
            if roxy_session is not None:
                snap = roxy_session.snapshot()
                if snap:
                    profile.browser_snapshot = snap
                    snap_ua = str(snap.get("user_agent") or "")
                    # 浏览器内 HttpOnly Cookie 以 CDP 导出为准
                    if snap.get("cookie_map"):
                        profile.cookies = snap["cookie_map"]
                    if snap.get("cookie_exp"):
                        profile.cookies_exp = snap["cookie_exp"]
                    cookies, cookies_exp = profile.cookies, profile.cookies_exp

            # ---- 10a. 组装指纹快照（与 muse2api 契约 v2 的 fingerprint 形状一致）----
            profile.fingerprint = build_fingerprint(
                os_name=profile.roxy_os,
                user_agent=snap_ua,
                impersonate=profile.impersonate,
                lang=profile.lang,
                country=profile.country,
            )

            # ---- 10b. 协议开启 Meta 2FA（TOTP），拿到 Base32 secret ----
            totp_secret = ""
            enable_2fa = bool(cfg.get("enable_2fa", True))
            if enable_2fa:
                ms = c.meta_session or (data.get("auth_meta_session") or {})
                frl_token = ms.get("frl_access_token") or ""
                frl_account_id = ms.get("frl_account_id") or profile.account_id or c.account_id or ""
                if frl_token and frl_account_id:
                    try:
                        totp_secret = meta_2fa.enable_totp(c, frl_token, frl_account_id)
                        if totp_secret:
                            profile.totp_secret = totp_secret
                            profile.extra["totp_secret"] = totp_secret
                            print(f"[10b] 协议已开启 Meta 2FA，TOTP secret 长度={len(totp_secret)}")
                        else:
                            print("[10b] 协议开启 Meta 2FA 未返回 secret")
                    except Exception as e:
                        print(f"[10b] 协议开启 Meta 2FA 失败（不影响注册）: {e}")
                else:
                    print("[10b] 缺少 frl_access_token/frl_account_id，跳过协议 2FA")
            else:
                print("[10b] enable_2fa=false，跳过 2FA")

            # ---- 10c. 经同一代理探测出口 IP（失败只告警留空，不阻断）----
            if (not profile.exit_ip) and (profile.proxy_dict or profile.proxy_url):
                try:
                    profile.exit_ip = probe_exit_ip(profile.proxy_dict or profile.proxy_url) or ""
                except Exception as ipe:  # noqa: BLE001 - probe_exit_ip 约定不抛，这里双保险
                    profile.exit_ip = ""
                    print(f"[10c] 警告: 出口 IP 探测异常（忽略）: {ipe}")
                if profile.exit_ip:
                    print(f"[10c] 出口 IP = {profile.exit_ip}")
                else:
                    print("[10c] 警告: 出口 IP 探测失败，exit_ip 留空（不阻断注册/同步）")
            _set_state(state, exit_ip=profile.exit_ip)

            # ---- 11. 同步到 muse2api（契约 v2：能力协商 + 幂等 + 重试；失败隔离不阻断落库）----
            _set_stage(state, "sync")
            muse2api_url = (cfg.get("muse2api_url") or os.environ.get("MUSE2API_URL") or "").strip()
            if muse2api_url and cookies.get("hatch_sess"):
                sync_ok, sync_info = _sync_profile_to_muse2api(
                    cfg, profile, cookies, cookies_exp, invite_max_uses,
                )
                _set_state(
                    state,
                    sync_ok=bool(sync_ok),
                    sync_error=sync_info.get("error") or "",
                    muse2api_account_id=profile.muse2api_account_id,
                )

            profile_store.save(profile)
            profile_saved = True
            print(f"[12] Profile 已持久化至数据库: {profile_store.db_path} (profile_id={profile.profile_id})")
            try:
                if neon_db.is_configured():
                    if neon_db.save_account_card_to_neon(
                        email, account_password, totp_secret,
                        own_invite_code=profile.own_invite_code,
                        invite_max_count=int(invite_max_uses or 3),
                        config=cfg,
                    ):
                        print("[12a] 已按 邮箱-密码-2fa 卡密格式写入云端数据库")
                    else:
                        print("[12a] 云端卡密写入失败（缺少邮箱或配置不完整）")
                else:
                    print("[12a] 未配置 NEON_DATABASE_URL，跳过云端卡密写入")
            except Exception as ce:
                print(f"[12a] 云端卡密写入失败: {ce}")

            # ---- 12b. 写入 Neon 接力库，供 GPT 项目按邮箱继续注册 ----
            try:
                if neon_db.is_configured():
                    if neon_db.save_profile_to_neon(profile, config=cfg):
                        print(f"[12b] 已写入 Neon 接力库: {email} (status=muse_registered)")
                    else:
                        print("[12b] Neon 未写入（缺少邮箱或配置不完整）")
                else:
                    print("[12b] 未配置 NEON_DATABASE_URL，跳过 Neon 写入")
            except Exception as ne:
                print(f"[12b] 写入 Neon 失败（Profile 仍已本地保存）: {ne}")

            _set_stage(state, "done")

            # ---- 收尾 ----
            if cfg.get("keep_mailbox", False):
                if provider == "cdk":
                    print(f"\n邮箱已保留 ({email})，收件 API: {box['id']}")
                elif provider == "tempmaillol":
                    print(f"\n邮箱已保留 ({email})，收件 token: {box['id']}")
                elif provider == "catchmail":
                    print(f"\n邮箱已保留 ({email})，可用 https://api.catchmail.io/api/v1/mailbox?address={email} 查看")
                elif provider == "throwawaymail":
                    print(f"\n邮箱已保留 ({email})，mailbox_id: {box['id']}")
                elif provider in ("luckmail", "luckmail_purchase"):
                    print(f"\n邮箱已保留 ({email})，可在 https://mails.luckyous.com 查看订单/已购邮箱")
                elif provider == "luckmail_outlook":
                    print(f"\n邮箱已保留 ({email})，可在 https://mails.luckyous.com 私有邮箱或 Outlook 查看")
                else:
                    print(f"\n邮箱已保留 ({email})，可在 https://chat-tempmail.com 继续查看")
            else:
                if provider == "cdk":
                    print(f"\n完成，本次使用 CDK 邮箱 ({email})")
                elif provider == "tempmaillol":
                    print(f"\n完成，本次使用 tempmail.lol 邮箱 ({email})")
                elif provider == "catchmail":
                    print(f"\n完成，本次使用 Catchmail 邮箱 ({email})")
                elif provider == "throwawaymail":
                    print(f"\n完成，本次使用 ThrowawayMail 邮箱 ({email})")
                elif provider in ("luckmail", "luckmail_purchase", "luckmail_outlook"):
                    print(f"\n完成，本次使用 LuckMail 邮箱 ({email})")
                else:
                    print("\n提示: 临时邮箱默认 1 小时过期；如需长期收信可调大 tempmail_expiry")

            sess = c.session_cookie()
            print(f"hatch_sess 长度 = {len(sess or '')}")
        finally:
            tm.close()
            if c is not None:
                c.close()
            if roxy_session is not None:
                if roxy_session.driver is not None and not profile.browser_snapshot:
                    try:
                        profile.browser_snapshot = roxy_session.snapshot()
                    except Exception as snap_err:  # noqa: BLE001
                        print(f"[清理] 导出 Roxy 快照失败: {snap_err}")
                roxy_session.close()
                profile.browser_status = "closed"
            # 兜底保存已构建的 Profile：
            # - Roxy 模式：总是再保存一次（browser_status / snapshot 可能已变）；
            # - 协议模式：仅在前面尚未成功落库时保存（如注册中途异常，已注册信息不丢失）。
            if profile is not None and (roxy_session is not None or not profile_saved):
                try:
                    profile_store.save(profile)
                    profile_saved = True
                except Exception as save_err:  # noqa: BLE001
                    print(f"[清理] 兜底保存 Profile 失败（profile_id={profile.profile_id}）: {save_err}")

    print(f"[清理] 隔离临时环境已自动删除（Roxy 环境已保留在数据库，可按 profile_id 恢复）")


def _cli(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description="Muse 自动注册（支持线程池批量调度）")
    parser.add_argument("--config", default="config.json", help="配置文件路径")
    parser.add_argument("--count", type=int, default=1, help="本轮注册账号数")
    parser.add_argument("--workers", type=int, default=0, help="并发线程数（默认读 batch_workers 或 1）")
    parser.add_argument("--max-per-ip", type=int, default=0, help="每条代理最多成功账号数（显式给出优先；未给出时 strict_proxy=true 强制 1，否则读 batch_max_per_ip 或 6）")
    parser.add_argument("--proxy-file", default="", help="代理池文件，每行一个代理")
    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    workers = args.workers or int(cfg.get("batch_workers") or 1)
    if args.count > 1 or workers > 1 or args.proxy_file or cfg.get("proxy_file") or cfg.get("proxy_pool"):
        from musepy.batch_runner import run_batch

        stats = run_batch(
            cfg,
            count=args.count,
            workers=workers,
            max_per_ip=args.max_per_ip or None,
            proxy_file=args.proxy_file or None,
        )
        print(f"\n批量完成: 总数={stats['total']} 成功={stats['ok']} 失败={stats['failed']} "
              f"换代理重试={stats['proxy_retries']} 换IP={stats['ip_switches']} 日志={stats['log_dir']}")
        if stats.get("run_report"):
            print(f"运行报告: {stats['run_report']}")
        sys.exit(0 if stats["failed"] == 0 and stats["ok"] > 0 else 1)
    try:
        main(cfg)
    except (MuseError, RoxyError, tempmail.TempMailError, tempmaillol.TempMailLolError, cdkmail.CdkMailError, catchmail.CatchmailError, throwawaymail.ThrowawayMailError) as e:
        print(f"失败: {e}")
        sys.exit(1)


if __name__ == "__main__":
    _cli()
