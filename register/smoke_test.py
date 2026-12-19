"""
测试环境冒烟测试（严格不实际获取邮箱、不扣费）

包含两部分：
1. 本地测试环境 Mock 服务 E2E 冒烟测试（完整验证 POST /api/v1/open/claim?format=json、
   GET /api/v1/open/claim-result、alias_filter、split 模式、400/403/409/429 状态码、
   wait_otp 轮询与不泄露 X-API-Identity、example_register.build_mail_client 配置接线）。
2. 线上只读/无效密钥非提取探针（可通过 --offline 跳过）：
   - GET https://cdk.veilimage.com/api-docs 返回 200
   - POST https://cdk.veilimage.com/api/v1/open/claim?format=json 使用无效测试密钥，
     验证鉴权拦截（401/403），实际获取邮箱数 = 0，扣费 = 0
   - GET https://cdk.veilimage.com/api/v1/open/claim-result 验证鉴权拦截（401/403）
   - MuseClient.open_home() / restart() 协议连通性验证（可通过 --skip-muse 跳过）
"""

import argparse
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# 确保本地 127.0.0.1 / localhost 测试请求不走宿主代理
for _env_key in ("NO_PROXY", "no_proxy"):
    _existing = os.environ.get(_env_key, "")
    _parts = [p.strip() for p in _existing.split(",") if p.strip()]
    for _host in ("127.0.0.1", "localhost"):
        if _host not in _parts:
            _parts.append(_host)
    os.environ[_env_key] = ",".join(_parts)

from curl_cffi import requests as cr

import example_register
from musepy import cdkmail, tempmail
from musepy.client import MuseClient
from musepy.muse2api_sync import Muse2ApiSync
from musepy.profiles import IsolatedProfileContext, ProfileStore
from musepy.proxy_pool import StickyProxyProvider

VALID_TEST_KEY = "IDK-test-valid-key"
INVALID_LIVE_KEY = "IDK-smoke-test-do-not-claim"

UNIT_PRICES = {
    "fast_food": 1,
    "mixed": 1.4,
    "premium": 2,
    "custom": 2.5,
}


class MockCdkState:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        with self.lock:
            self.balance = 1000.0
            self.order_seq = 0
            self.idempotency_cache = {}
            self.claim_requests = []
            self.mail_polls = {}
            self.mail_leaked_identity = []


class _MockCdkHandler(BaseHTTPRequestHandler):
    state: MockCdkState = None

    def log_message(self, format, *args):
        return

    def _send_json(self, status, payload, headers=None):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        if headers:
            for k, v in headers.items():
                self.send_header(k, str(v))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        return json.loads(raw)

    def _check_auth(self):
        ident = self.headers.get("X-API-Identity")
        if ident != VALID_TEST_KEY:
            self._send_json(403, {"success": False, "error": "身份密钥无效"})
            return False
        return True

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != "/api/v1/open/claim":
            self._send_json(404, {"success": False, "error": "not found"})
            return

        if not self._check_auth():
            return

        qs = parse_qs(parsed.query)
        fmt = (qs.get("format") or ["json"])[0]
        if fmt != "json":
            self._send_json(400, {"success": False, "error": f"unsupported format: {fmt}"})
            return

        try:
            body = self._read_json_body()
        except Exception:
            self._send_json(400, {"success": False, "error": "invalid json"})
            return

        category = body.get("category")
        quantity = body.get("quantity")
        request_id = body.get("request_id") or self.headers.get("Idempotency-Key") or ""
        alias_filter = body.get("alias_filter") or ""

        if category not in UNIT_PRICES or not isinstance(quantity, int) or quantity < 1:
            self._send_json(400, {"success": False, "error": "参数错误"})
            return

        if request_id == "trigger-429":
            self._send_json(
                429,
                {"success": False, "error": "请求过于频繁"},
                headers={"Retry-After": "3"},
            )
            return

        if category == "custom" and quantity == 999:
            self._send_json(409, {"success": False, "error": "余额不足"})
            return

        host = self.headers.get("Host") or f"127.0.0.1:{self.server.server_port}"
        base_url = f"http://{host}"
        params_sig = (category, quantity, alias_filter)

        with self.state.lock:
            self.state.claim_requests.append({
                "path": self.path,
                "body": body,
                "identity": self.headers.get("X-API-Identity"),
            })

            if request_id and request_id in self.state.idempotency_cache:
                cached_sig, cached_resp = self.state.idempotency_cache[request_id]
                if cached_sig != params_sig:
                    self._send_json(409, {"success": False, "error": "request_id 参数不一致"})
                    return
                self._send_json(200, cached_resp)
                return

            self.state.order_seq += 1
            order_id = f"EXT-SMOKE-{self.state.order_seq:04d}"
            price = UNIT_PRICES[category]
            current_balance = self.state.balance
            charged = round(quantity * price, 4)
            remaining_balance = round(current_balance - charged, 4)
            self.state.balance = remaining_balance

            items = []
            for idx in range(quantity):
                token = f"{self.state.order_seq}-{idx + 1}"
                if alias_filter == "fallback-body":
                    recv_path = f"/mail/fallback/{token}"
                else:
                    recv_path = f"/mail/recv/{token}"
                items.append({
                    "email": f"smoke_{token}@example.test",
                    "receive_api": f"{base_url}{recv_path}",
                    "split_email": f"smoke_{token}+split@example.test",
                    "split_api": f"{base_url}/mail/split/{token}",
                })

            resp = {
                "success": True,
                "data": {
                    "cdk": "USR-SMOKE",
                    "order_id": order_id,
                    "request_id": request_id,
                    "requested": quantity,
                    "allocated": quantity,
                    "current_balance": current_balance,
                    "charged": charged,
                    "remaining_balance": remaining_balance,
                    "items": items,
                },
            }
            if request_id:
                self.state.idempotency_cache[request_id] = (params_sig, resp)

        self._send_json(200, resp)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/v1/open/claim-result":
            if not self._check_auth():
                return
            qs = parse_qs(parsed.query)
            req_id = (qs.get("request_id") or [""])[0]
            with self.state.lock:
                entry = self.state.idempotency_cache.get(req_id)
            if not entry:
                self._send_json(404, {"success": False, "error": "未找到成功结果"})
                return
            self._send_json(200, entry[1])
            return

        if parsed.path.startswith("/mail/"):
            with self.state.lock:
                if "X-API-Identity" in self.headers:
                    self.state.mail_leaked_identity.append((parsed.path, self.headers.get("X-API-Identity")))
                count = self.state.mail_polls.get(parsed.path, 0) + 1
                self.state.mail_polls[parsed.path] = count

            if count == 1:
                self._send_json(404, {"detail": "no message yet"})
                return

            if parsed.path.startswith("/mail/fallback/"):
                self._send_json(200, {
                    "from_address": "noreply@muse.ai",
                    "subject": "Muse Verification",
                    "content": "Your verification code is 778899. Valid for 10 minutes.",
                })
                return

            if parsed.path.startswith("/mail/split/"):
                self._send_json(200, {
                    "code": "246810",
                    "from_address": "noreply@muse.ai",
                    "subject": "Muse Split Code",
                })
                return

            self._send_json(200, {
                "code": "654321",
                "from_address": "noreply@muse.ai",
                "subject": "Muse Verification Code",
            })
            return

        self._send_json(404, {"success": False, "error": "not found"})


class CdkOpenClaimSmokeTest(unittest.TestCase):
    server = None
    state = None
    base_url = None

    @classmethod
    def setUpClass(cls):
        cls.state = MockCdkState()

        class BoundHandler(_MockCdkHandler):
            state = cls.state

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), BoundHandler)
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        if cls.server is not None:
            cls.server.shutdown()
            cls.server.server_close()

    def setUp(self):
        self.state.reset()

    def test_claim_open_endpoint_and_metadata(self):
        cm = cdkmail.CdkMail(VALID_TEST_KEY, category="premium", base_url=self.base_url)
        try:
            items = cm.claim(quantity=2)
            self.assertEqual(len(items), 2)
            self.assertIn("email", items[0])
            self.assertIn("receive_api", items[0])
            self.assertIn("split_email", items[0])
            self.assertIn("split_api", items[0])
            self.assertIsNotNone(cm.last_claim)
            self.assertEqual(cm.last_claim["order_id"], "EXT-SMOKE-0001")
            self.assertEqual(cm.last_claim["charged"], 4)
            self.assertEqual(cm.last_claim["remaining_balance"], 996)
            self.assertEqual(self.state.claim_requests[0]["path"], "/api/v1/open/claim?format=json")
            self.assertEqual(self.state.claim_requests[0]["body"], {"quantity": 2, "category": "premium"})
        finally:
            cm.close()

    def test_create_original_and_split_modes(self):
        cm = cdkmail.CdkMail(VALID_TEST_KEY, category="mixed", base_url=self.base_url)
        try:
            box_orig = cm.create()
            self.assertEqual(box_orig["email"], box_orig["original_email"])
            self.assertEqual(box_orig["id"], box_orig["receive_api"])
            self.assertTrue(box_orig["split_email"])
            self.assertTrue(box_orig["split_api"])

            box_split = cm.create(use_split=True)
            self.assertEqual(box_split["email"], box_split["split_email"])
            self.assertEqual(box_split["id"], box_split["split_api"])
        finally:
            cm.close()

    def test_alias_filter_forwarded(self):
        cm = cdkmail.CdkMail(
            VALID_TEST_KEY,
            category="fast_food",
            base_url=self.base_url,
            alias_filter="two_consecutive_digits",
        )
        try:
            cm.claim(quantity=1)
            self.assertEqual(
                self.state.claim_requests[0]["body"],
                {
                    "quantity": 1,
                    "category": "fast_food",
                    "alias_filter": "two_consecutive_digits",
                },
            )
        finally:
            cm.close()

    def test_request_id_idempotency_and_claim_result(self):
        cm = cdkmail.CdkMail(VALID_TEST_KEY, category="mixed", base_url=self.base_url)
        try:
            first = cm.claim_detail(quantity=1, request_id="req-smoke-001")
            second = cm.claim_detail(quantity=1, request_id="req-smoke-001")
            self.assertEqual(first["order_id"], second["order_id"])
            self.assertEqual(self.state.balance, 998.6)

            reconciled = cm.claim_result("req-smoke-001")
            self.assertEqual(reconciled["order_id"], first["order_id"])

            with self.assertRaises(cdkmail.CdkMailError) as ctx_conflict:
                cm.claim_detail(quantity=2, request_id="req-smoke-001")
            self.assertEqual(ctx_conflict.exception.status_code, 409)

            with self.assertRaises(cdkmail.CdkMailError) as ctx_missing:
                cm.claim_result("req-does-not-exist")
            self.assertEqual(ctx_missing.exception.status_code, 404)
        finally:
            cm.close()

    def test_error_statuses_400_403_409_429(self):
        bad_cm = cdkmail.CdkMail("IDK-wrong", category="mixed", base_url=self.base_url)
        try:
            with self.assertRaises(cdkmail.CdkMailError) as ctx_403:
                bad_cm.claim(1)
            self.assertEqual(ctx_403.exception.status_code, 403)
        finally:
            bad_cm.close()

        cm = cdkmail.CdkMail(VALID_TEST_KEY, category="mixed", base_url=self.base_url)
        try:
            with self.assertRaises(cdkmail.CdkMailError) as ctx_400:
                cm.claim(quantity=1, category="nonexistent_cat")
            self.assertEqual(ctx_400.exception.status_code, 400)

            with self.assertRaises(cdkmail.CdkMailError) as ctx_409:
                cm.claim(quantity=999, category="custom")
            self.assertEqual(ctx_409.exception.status_code, 409)

            with self.assertRaises(cdkmail.CdkMailError) as ctx_429:
                cm.claim(quantity=1, request_id="trigger-429")
            self.assertEqual(ctx_429.exception.status_code, 429)
            self.assertEqual(ctx_429.exception.retry_after, 3)

            with self.assertRaises(ValueError):
                cm.claim(quantity=0)
        finally:
            cm.close()

    def test_wait_otp_polling_no_key_leak_and_fallback(self):
        cm = cdkmail.CdkMail(VALID_TEST_KEY, category="mixed", base_url=self.base_url)
        try:
            box = cm.create()
            otp, data = cm.wait_otp(
                box["id"],
                sender_contains="muse.ai",
                subject_contains="Verification",
                timeout=5,
                poll_interval=0.05,
            )
            self.assertEqual(otp, "654321")
            self.assertEqual(data["subject"], "Muse Verification Code")

            box_fb = cm.create(alias_filter="fallback-body")
            otp_fb, _ = cm.wait_otp(box_fb["id"], timeout=5, poll_interval=0.05)
            self.assertEqual(otp_fb, "778899")

            box_split = cm.create(use_split=True)
            otp_split, _ = cm.wait_otp(box_split["id"], timeout=5, poll_interval=0.05)
            self.assertEqual(otp_split, "246810")

            self.assertEqual(self.state.mail_leaked_identity, [])
        finally:
            cm.close()

    def test_example_register_config_wiring(self):
        cfg = {
            "cdk_identity_key": VALID_TEST_KEY,
            "cdk_category": "premium",
            "cdk_alias_filter": "two_consecutive_digits",
            "cdk_use_split": True,
            "cdk_base_url": self.base_url,
            "tempmail_api_key": "YOUR_CHAT_TEMPMAIL_API_KEY",
        }
        provider, tm = example_register.build_mail_client(cfg)
        try:
            self.assertEqual(provider, "cdk")
            self.assertIsInstance(tm, cdkmail.CdkMail)
            box = tm.create(request_id="req-wiring-001")
            self.assertEqual(box["email"], box["split_email"])
            self.assertEqual(box["charged"], 2)
        finally:
            tm.close()

        prev_key = os.environ.get("CDK_IDENTITY_KEY")
        try:
            os.environ["CDK_IDENTITY_KEY"] = VALID_TEST_KEY
            provider_env, tm_env = example_register.build_mail_client({"cdk_base_url": self.base_url})
            try:
                self.assertEqual(provider_env, "cdk")
                self.assertEqual(tm_env.identity_key, VALID_TEST_KEY)
            finally:
                tm_env.close()
        finally:
            if prev_key is None:
                os.environ.pop("CDK_IDENTITY_KEY", None)
            else:
                os.environ["CDK_IDENTITY_KEY"] = prev_key

        provider_tm, tm_fallback = example_register.build_mail_client({"tempmail_api_key": "tm-dummy-key"})
        try:
            self.assertEqual(provider_tm, "tempmail")
            self.assertIsInstance(tm_fallback, tempmail.TempMail)
        finally:
            tm_fallback.close()


class ProfileAndProxySyncSmokeTest(unittest.TestCase):
    def test_sticky_proxy_presets_and_unique_sessions(self):
        for name in ("iproyal", "decodo", "dataimpulse", "oxylabs"):
            provider = StickyProxyProvider(
                provider=name,
                username="demo_user",
                password="demo_password",
                country="jp",
                ttl_minutes=45,
            )
            p1 = provider.allocate()
            p2 = provider.allocate()
            self.assertNotEqual(p1.session_id, p2.session_id)
            self.assertNotEqual(p1.url, p2.url)
            self.assertIn("***@", p1.masked_url())
            m2a = p1.to_muse2api_proxy()
            self.assertTrue(m2a["server"].startswith("http://"))
            self.assertNotIn("@", m2a["server"])
            self.assertTrue(m2a["username"])

        cfg_provider = StickyProxyProvider.from_config({
            "proxy_provider": "custom",
            "proxy_template": "http://{username}:{password}@proxy.local:8080/{country}/{session}/{ttl}",
            "proxy_username": "u1",
            "proxy_password": "p1",
            "proxy_country": "us",
            "proxy_ttl_minutes": 15,
        })
        self.assertIsNotNone(cfg_provider)
        alloc = cfg_provider.allocate(session_id="abc123")
        self.assertEqual(alloc.url, "http://u1:p1@proxy.local:8080/us/abc123/15")

    def test_isolated_profile_cleanup_and_sqlite_restore(self):
        import tempfile

        provider = StickyProxyProvider(
            provider="iproyal",
            username="u1",
            password="p1",
            country="jp",
            ttl_minutes=30,
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "profiles.sqlite3")
            store = ProfileStore(db_path)

            temp_dir_seen = None
            with IsolatedProfileContext(proxy_provider=provider, country="jp") as pctx:
                temp_dir_seen = pctx.temp_dir
                self.assertTrue(os.path.isdir(temp_dir_seen))
                self.assertTrue(os.path.isfile(os.path.join(temp_dir_seen, "profile.json")))
                self.assertEqual(pctx.profile.lang, "ja")
                self.assertTrue(pctx.profile.first_name)
                self.assertTrue(pctx.profile.last_name)

                c = MuseClient(
                    proxy=pctx.proxy_alloc.url,
                    impersonate=pctx.profile.impersonate,
                    lang=pctx.profile.lang,
                    waterfall_id=pctx.profile.waterfall_id,
                )
                try:
                    c.csrf = "csrf-demo"
                    h1 = c._auth_headers()
                    h2 = c._auth_headers()
                    self.assertEqual(h1["X-Hatch-Waterfall-Id"], pctx.profile.waterfall_id)
                    self.assertEqual(h1["X-Hatch-Waterfall-Id"], h2["X-Hatch-Waterfall-Id"])
                    c.load_cookies({"hatch_sess": "sess-token-abc", "__Host-hatch_one_tap": "ot-xyz"})
                    cookies, cookies_exp = c.export_cookies()
                    self.assertEqual(cookies["hatch_sess"], "sess-token-abc")
                finally:
                    c.close()

                pctx.profile.email = "smoke_user@example.test"
                pctx.profile.account_id = "acc-999"
                pctx.profile.cookies = cookies
                pctx.profile.cookies_exp = cookies_exp
                pctx.profile.own_invite_code = "CODE99"
                pctx.profile.muse2api_account_id = "m2a-001"
                pctx.profile.status = "active"
                store.save(pctx.profile)

            # 退出上下文后必须自动删除临时运行目录
            self.assertFalse(os.path.exists(temp_dir_seen))

            # 可随时按 email / account_id / muse2api_account_id 提取并恢复环境
            restored_profile, restored_client = store.restore_client("smoke_user@example.test")
            try:
                self.assertEqual(restored_profile.own_invite_code, "CODE99")
                self.assertEqual(restored_client.session_cookie("hatch_sess"), "sess-token-abc")
                self.assertEqual(restored_client.waterfall_id, restored_profile.waterfall_id)
                self.assertEqual(restored_client.impersonate if hasattr(restored_client, "impersonate") else restored_client.fp, restored_profile.impersonate)
                export_path = os.path.join(tmpdir, "exported.json")
                exported = store.export_profile("m2a-001", export_path)
                self.assertTrue(os.path.isfile(export_path))
                self.assertEqual(exported["email"], "smoke_user@example.test")
            finally:
                restored_client.close()

    def test_muse2api_immediate_sync(self):
        received = {"add": None, "keepalive": None, "auth": []}

        class MockMuse2ApiHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                received["auth"].append(self.headers.get("Authorization"))
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                if self.path == "/admin/accounts":
                    received["add"] = body
                    resp = {"added": [{"id": "m2a_acc_01", "label": body.get("label")}], "count": 1}
                elif self.path == "/admin/accounts/m2a_acc_01/keepalive":
                    received["keepalive"] = True
                    resp = {"ok": True, "id": "m2a_acc_01"}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                raw = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), MockMuse2ApiHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            syncer = Muse2ApiSync(f"http://127.0.0.1:{srv.server_port}", api_key="m2a_test_secret")
            try:
                res = syncer.sync_account(
                    label="sync_test@example.test",
                    cookies={"hatch_sess": "sess-123"},
                    cookies_exp={"hatch_sess": 1900000000},
                    proxy={"server": "http://geo.iproyal.com:12321", "username": "u", "password": "p"},
                    registered_at=1700000000,
                    own_invite_code="INV888",
                    profile_id="prof_01",
                    trigger_keepalive=True,
                    fill_invite=True,  # 显式开启：mock 无 GET /admin/meta → 视为旧服务端，第 3 次带鉴权头请求为 invite-sync（404 容忍）
                )
            finally:
                syncer.close()
            self.assertEqual(res["account_id"], "m2a_acc_01")
            self.assertTrue(received["keepalive"])
            self.assertEqual(received["auth"], ["Bearer m2a_test_secret", "Bearer m2a_test_secret", "Bearer m2a_test_secret"])
            self.assertEqual(received["add"]["own_invite_code"], "INV888")
            self.assertEqual(received["add"]["profile_id"], "prof_01")
            self.assertEqual(received["add"]["registered_at"], 1700000000)
            self.assertEqual(received["add"]["proxy"]["server"], "http://geo.iproyal.com:12321")
        finally:
            srv.shutdown()
            srv.server_close()


class MockRoxyState:
    def __init__(self):
        self.reset()

    def reset(self):
        self.token = "tok-test"
        self.created = []
        self.opened = []
        self.closed = []
        self.deleted = []
        self.conflict_left = 1
        self.next_id = 700


class _MockRoxyHandler(BaseHTTPRequestHandler):
    state: MockRoxyState = None

    def log_message(self, format, *args):
        return

    def _send_json(self, status, payload):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def _auth(self):
        if self.headers.get("token") != self.state.token:
            self._send_json(401, {"code": 401, "msg": "bad token"})
            return False
        return True

    def do_GET(self):
        if not self._auth():
            return
        if self.path.startswith("/browser/workspace"):
            self._send_json(200, {
                "code": 0,
                "data": {"rows": [{
                    "id": "ws_100",
                    "workspaceName": "Team",
                    "project_details": [{"projectId": "proj_9", "projectName": "Muse"}],
                }]},
            })
            return
        self._send_json(404, {"code": 404, "msg": "not found"})

    def do_POST(self):
        if not self._auth():
            return
        body = self._read_body()
        st = self.state
        if self.path == "/browser/create":
            if body.get("name") == "conflict" and st.conflict_left > 0:
                st.conflict_left -= 1
                self._send_json(200, {"code": 500, "msg": "正在创建中，请稍等！"})
                return
            st.next_id += 1
            st.created.append(body)
            self._send_json(200, {"code": 0, "data": {"dirId": str(st.next_id)}})
            return
        if self.path == "/browser/open":
            dir_id = str(body.get("dirId"))
            st.opened.append(body)
            if dir_id == "missing":
                self._send_json(200, {"code": 404, "msg": "环境不存在"})
                return
            self._send_json(200, {"code": 0, "data": {
                "debuggerAddress": "127.0.0.1:9222",
                "pid": 1234,
            }})
            return
        if self.path == "/browser/close":
            st.closed.append(str(body.get("dirId")))
            self._send_json(200, {"code": 0, "data": {}})
            return
        if self.path == "/browser/delete":
            st.deleted.extend(str(x) for x in (body.get("dirIds") or []))
            self._send_json(200, {"code": 0, "data": {}})
            return
        self._send_json(404, {"code": 404, "msg": "not found"})


class FakeDriver:
    """模拟 Selenium WebDriver：execute_async_script 返回协议响应，不启动真实浏览器。"""

    def __init__(self, router=None):
        self.router = router or (lambda m, u, h, b: {"status": 200, "text": "{}", "headers": {}, "url": u})
        self.cookies = [
            {"name": "hatch_sess", "value": "sess-via-browser", "domain": ".muse.ai",
             "path": "/", "expiry": 1900000000, "httpOnly": True},
        ]
        self.visited = []
        self.current_url = ""
        self.fetch_calls = []
        self.scripts = []
        self.storage = {"localStorage": {}, "sessionStorage": {}}
        self.quit_called = False

    def set_script_timeout(self, timeout):
        self.script_timeout = timeout

    def get(self, url):
        self.visited.append(url)
        self.current_url = url

    def get_cookies(self):
        return [dict(c) for c in self.cookies]

    def add_cookie(self, cookie):
        self.cookies.append(dict(cookie))

    def delete_all_cookies(self):
        self.cookies = []

    def execute_async_script(self, script, *args):
        self.scripts.append(script)
        url, method, headers, body = args
        self.fetch_calls.append({"method": method, "url": url, "headers": headers, "body": body})
        return self.router(method, url, headers, body)

    def execute_script(self, script, *args):
        for kind in ("localStorage", "sessionStorage"):
            if f"window.{kind}" in script:
                if args:
                    self.storage[kind].update(args[0])
                    return True
                return dict(self.storage[kind])
        if "navigator.userAgent" in script:
            return "Mozilla/5.0 FakeRoxy"
        return None

    def quit(self):
        self.quit_called = True


class RoxyProtocolRegistrationSmokeTest(unittest.TestCase):
    def _start_roxy_server(self):
        state = MockRoxyState()

        class Bound(_MockRoxyHandler):
            pass

        Bound.state = state
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Bound)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{srv.server_port}"
        return state, base

    def _client(self, base):
        from musepy.roxy_client import RoxyBrowserClient, RoxyConfig

        return RoxyBrowserClient(RoxyConfig(
            api_base=base,
            api_token="tok-test",
            create_interval=0.0,
            api_retry_delay=0.01,
            api_retries=2,
        ))

    def test_proxy_info_and_roxy_api_lifecycle(self):
        from musepy.roxy_client import RoxyError, proxy_url_to_roxy_info

        info = proxy_url_to_roxy_info(
            "http://user1:p%40ss@geo.iproyal.com:12321","IPRust.io"
        )
        self.assertEqual(info["protocol"], "HTTP")
        self.assertEqual(info["host"], "geo.iproyal.com")
        self.assertEqual(info["port"], "12321")
        self.assertEqual(info["proxyUserName"], "user1")
        self.assertEqual(info["proxyPassword"], "p@ss")
        self.assertEqual(info["checkChannel"], "IPRust.io")

        state, base = self._start_roxy_server()
        client = self._client(base)
        wid, pid = client.resolve_ids()
        self.assertEqual((wid, pid), ("ws_100", "proj_9"))

        # 首次 create 返回“正在创建中”，应自动重试成功
        profile_id = client.create_profile(name="conflict", os_name="Windows", proxy_info=info)
        self.assertTrue(profile_id.isdigit())
        self.assertEqual(len(state.created), 1)
        self.assertEqual(state.created[0]["workspaceId"], "ws_100")
        self.assertEqual(state.created[0]["projectId"], "proj_9")
        self.assertEqual(state.created[0]["os"], "Windows")
        self.assertEqual(state.created[0]["proxyInfo"]["host"], "geo.iproyal.com")

        opened = client.open_profile(profile_id, headless=True)
        self.assertEqual(opened.debugger_address, "127.0.0.1:9222")
        self.assertTrue(opened.has_driver_target)
        self.assertEqual(state.opened[-1]["headless"], True)

        client.close_profile(profile_id)
        self.assertIn(profile_id, state.closed)
        client.delete_profile(profile_id)
        self.assertIn(profile_id, state.deleted)

        bad = self._client(base)
        bad.cfg.api_token = "wrong"
        with self.assertRaises(RoxyError):
            bad.list_workspaces()

    def test_protocol_over_browser_fetch_without_dom(self):
        from musepy.browser_transport import BrowserSession

        responses = {
            "/api/auth/native/restart": (201, {"csrf_token": "csrf-over-fetch"}),
            "/api/auth/native/send-otp": (201, {}),
            "/api/auth/native/confirm-otp": (200, {}),
            "/api/auth/native/register-completion": (200, {"auth_meta_session": {"frl_account_id": "acc_fetch_1"}}),
            "/api/auth/caa-events": (200, {}),
        }
        calls = []

        def router(method, url, headers, body):
            from urllib.parse import urlparse as _up

            path = _up(url).path
            calls.append((method, path, headers, body))
            if method == "GET" and path == "/":
                return {"status": 200, "text": "<html>muse</html>", "headers": {}, "url": url}
            if path in responses:
                status, payload = responses[path]
                return {"status": status, "text": json.dumps(payload), "headers": {}, "url": url}
            return {"status": 200, "text": "{}", "headers": {}, "url": url}

        driver = FakeDriver(router)
        transport = BrowserSession(driver, timeout=10)
        c = MuseClient(lang="ja", waterfall_id="wf-1", session=transport)
        try:
            home = c.open_home()
            self.assertEqual(home.status_code, 200)
            # 所有请求都在 muse.ai 页面内用 fetch 发起，Cookie 由浏览器携带
            self.assertIn("https://muse.ai/robots.txt", driver.visited)
            self.assertTrue(all("credentials: 'include'" in s for s in driver.scripts))
            self.assertEqual(driver.fetch_calls[0]["method"], "GET")

            csrf = c.restart()
            self.assertEqual(csrf, "csrf-over-fetch")
            restart_call = [x for x in calls if x[1] == "/api/auth/native/restart"][0]
            self.assertEqual(json.loads(restart_call[3]), {"resume": False})

            c.send_otp("a@example.test")
            c.confirm_otp("123456")
            confirm_call = [x for x in calls if x[1] == "/api/auth/native/confirm-otp"][0]
            confirm_body = json.loads(confirm_call[3])
            self.assertTrue(confirm_body["supports_muse_link_transparency"])
            self.assertIn("X-Hatch-CSRF-Token", {k: v for k, v in confirm_call[2].items()})
            self.assertNotIn("impersonate", confirm_call[2])

            data = c.register_completion("1990-01-01", "Shota", "Sato")
            self.assertEqual(c.account_id, "acc_fetch_1")
            self.assertEqual(data["auth_meta_session"]["frl_account_id"], "acc_fetch_1")

            # 埋点同样走浏览器 fetch
            caa_mod = __import__("musepy.caa", fromlist=["Caa"])
            caa_mod.Caa("", "ja", waterfall_id="wf-1").otp_typed(c.s)
            self.assertTrue(any(x[1] == "/api/auth/caa-events" for x in calls))

            cookies, cookies_exp = c.export_cookies()
            self.assertEqual(cookies["hatch_sess"], "sess-via-browser")
            self.assertEqual(cookies_exp["hatch_sess"], 1900000000)
            self.assertEqual(c.session_cookie("hatch_sess"), "sess-via-browser")
        finally:
            c.close()
        # 外部传入的 transport 不由 MuseClient 关闭
        self.assertFalse(driver.quit_called)

    def test_profile_store_roxy_fields_and_legacy_migration(self):
        import sqlite3
        import tempfile
        from musepy.profiles import AccountProfile

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "legacy.sqlite3")
            # 模拟旧版数据库：没有 driver / roxy_profile_id / browser_status 列
            legacy = sqlite3.connect(db_path)
            legacy.execute(
                """CREATE TABLE profiles (
                    profile_id TEXT PRIMARY KEY, email TEXT NOT NULL DEFAULT '',
                    account_id TEXT NOT NULL DEFAULT '', muse2api_account_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'created', created_at INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL DEFAULT 0, data_json TEXT NOT NULL)"""
            )
            old = AccountProfile(profile_id="old1", email="old@example.test", status="active")
            old.created_at = 1700000000
            legacy.execute(
                "INSERT INTO profiles VALUES (?,?,?,?,?,?,?,?)",
                ("old1", "old@example.test", "", "", "active", 1700000000, 1700000000,
                 json.dumps(old.to_dict(), ensure_ascii=False)),
            )
            legacy.commit()
            legacy.close()

            store = ProfileStore(db_path)
            probe = sqlite3.connect(db_path)
            try:
                cols = {r[1] for r in probe.execute("PRAGMA table_info(profiles)")}
            finally:
                probe.close()
            self.assertTrue({"driver", "roxy_profile_id", "browser_status"}.issubset(cols))
            loaded_old = store.get("old@example.test")
            self.assertEqual(loaded_old.profile_id, "old1")

            p = AccountProfile(
                profile_id="p-roxy",
                email="roxy@example.test",
                driver="roxy",
                roxy_profile_id="700",
                roxy_workspace_id="ws_100",
                roxy_os="Windows",
                roxy_profile_name="muse-abcd",
                roxy_proxy_info={"host": "geo.iproyal.com", "port": "12321"},
                browser_status="closed",
                browser_snapshot={"cookies": [{"name": "hatch_sess", "value": "v1"}], "cookie_map": {"hatch_sess": "v1"}},
                last_opened_at=1711111111,
            )
            store.save(p)
            got = store.get("700")
            self.assertEqual(got.profile_id, "p-roxy")
            self.assertEqual(got.roxy_os, "Windows")
            self.assertEqual(got.browser_snapshot["cookie_map"]["hatch_sess"], "v1")
            self.assertEqual(got.roxy_proxy_info["host"], "geo.iproyal.com")

    def test_roxy_session_snapshot_and_restore_reuse_or_recreate(self):
        import tempfile
        from musepy.profiles import IsolatedProfileContext, ProfileStore
        from musepy.roxy_session import RoxySession, restore_roxy_session

        state, base = self._start_roxy_server()
        client = self._client(base)
        drivers = []

        def factory(opened):
            drv = FakeDriver()
            drivers.append(drv)
            return drv

        with tempfile.TemporaryDirectory() as tmpdir:
            store = ProfileStore(os.path.join(tmpdir, "profiles.sqlite3"))
            with IsolatedProfileContext(country="jp") as pctx:
                profile = pctx.profile
                profile.driver = "roxy"
                profile.email = "roxy_restore@example.test"
                roxy = RoxySession(client, driver_factory=factory, keep_profile=True)
                try:
                    profile.roxy_os = "Windows"
                    profile.roxy_profile_name = "muse-smoke"
                    pid = roxy.create(name="muse-smoke", os_name="Windows")
                    profile.roxy_profile_id = pid
                    profile.roxy_workspace_id = client.cfg.workspace_id
                    roxy.open()
                    transport = roxy.attach()
                    self.assertIsNotNone(transport)
                    drivers[-1].storage["localStorage"]["k"] = "v"
                    snap = roxy.snapshot()
                    profile.browser_snapshot = snap
                    profile.cookies = snap["cookie_map"]
                    profile.cookies_exp = snap["cookie_exp"]
                    profile.status = "active"
                finally:
                    roxy.close()
                profile.browser_status = "closed"
                store.save(profile)

            self.assertTrue(drivers[0].quit_called)
            self.assertIn(profile.roxy_profile_id, state.closed)
            self.assertEqual(state.deleted, [])  # 保留环境供恢复
            self.assertEqual(profile.browser_snapshot["local_storage"], {"k": "v"})
            self.assertEqual(profile.browser_snapshot["cookie_map"]["hatch_sess"], "sess-via-browser")

            # 恢复：复用同一个 Roxy 环境，写回 Cookie 与存储
            restore_driver = FakeDriver()
            restored, session, transport = restore_roxy_session(
                store,
                "roxy_restore@example.test",
                roxy_client=client,
                driver_factory=lambda _: restore_driver,
            )
            try:
                self.assertEqual(restored.roxy_profile_id, profile.roxy_profile_id)
                self.assertEqual(len(state.created), 1)  # 复用已保存环境，不重复创建
                self.assertEqual(restore_driver.visited[0], "https://muse.ai/robots.txt")
                self.assertEqual(restore_driver.storage["localStorage"], {"k": "v"})
                self.assertEqual(transport.cookies.get("hatch_sess"), "sess-via-browser")
                self.assertEqual(restored.browser_status, "open")
            finally:
                session.close()

            # 环境丢失时：自动按保存的 OS/代理重建，并把快照 Cookie 写回
            stored = store.get("roxy_restore@example.test")
            stored.roxy_profile_id = "missing"
            stored.proxy_url = "http://u:p@geo.iproyal.com:12321"
            store.save(stored)
            recreate_driver = FakeDriver()
            restored2, session2, transport2 = restore_roxy_session(
                store,
                "roxy_restore@example.test",
                roxy_client=client,
                driver_factory=lambda _: recreate_driver,
            )
            try:
                self.assertNotEqual(restored2.roxy_profile_id, "missing")
                self.assertTrue(restored2.roxy_profile_id.isdigit())
                self.assertEqual(state.created[-1]["os"], "Windows")
                self.assertEqual(state.created[-1]["proxyInfo"]["host"], "geo.iproyal.com")
                self.assertEqual(restored2.browser_status, "open")
                self.assertEqual(transport2.cookies.get("hatch_sess"), "sess-via-browser")
            finally:
                session2.close()


class LiveNonClaimingSmokeTest(unittest.TestCase):
    run_live = True
    run_muse = True

    def setUp(self):
        if not self.run_live:
            self.skipTest("已通过 --offline 跳过线上非提取探针")

    def test_live_cdk_api_docs_reachable(self):
        s = cr.Session(timeout=15)
        try:
            r = s.get(cdkmail.BASE + "/api-docs")
            self.assertEqual(r.status_code, 200)
            self.assertIn("/api/v1/open/claim", r.text)
        finally:
            s.close()

    def test_live_cdk_open_claim_auth_gate_no_claim(self):
        cm = cdkmail.CdkMail(INVALID_LIVE_KEY, category="mixed", timeout=15)
        try:
            with self.assertRaises(cdkmail.CdkMailError) as ctx:
                cm.claim(quantity=1)
            self.assertIn(ctx.exception.status_code, (401, 403))
        finally:
            cm.close()

    def test_live_cdk_claim_result_auth_gate(self):
        cm = cdkmail.CdkMail(INVALID_LIVE_KEY, category="mixed", timeout=15)
        try:
            with self.assertRaises(cdkmail.CdkMailError) as ctx:
                cm.claim_result("smoke-test-nonexistent")
            self.assertIn(ctx.exception.status_code, (401, 403))
        finally:
            cm.close()

    def test_live_muse_client_smoke(self):
        if not self.run_muse:
            self.skipTest("已通过 --skip-muse 跳过 muse.ai 协议探针")
        c = MuseClient(impersonate="chrome131", lang="ja", timeout=15)
        try:
            home = c.open_home()
            self.assertEqual(home.status_code, 200)
            csrf = c.restart()
            self.assertTrue(csrf)
        finally:
            c.close()


class BatchRunnerSmokeTest(unittest.TestCase):
    def test_batch_threadpool_exclusive_proxy_and_presend_retry(self):
        import tempfile
        import time
        from musepy.batch_runner import run_batch

        lock = threading.Lock()
        active = {}
        failed = {"done": False}

        def runner(cfg, proxy_alloc=None, state=None):
            self.assertIsNotNone(proxy_alloc)
            url = proxy_alloc.url
            with lock:
                self.assertNotIn(url, active)
                active[url] = True
                do_fail = not failed["done"]
                if do_fail:
                    failed["done"] = True
                    active.pop(url, None)
            if do_fail:
                raise ConnectionError("curl: (28) timed out")
            time.sleep(0.05)
            with lock:
                active.pop(url, None)

        with tempfile.TemporaryDirectory() as d:
            stats = run_batch(
                {"run_report_dir": d},
                count=3,
                workers=3,
                max_per_ip=3,
                proxy_pool=["1.1.1.1:8000", "2.2.2.2:9000:u:p", "3.3.3.3:7000", "4.4.4.4:7000"],
                runner=runner,
                log_dir=d,
                echo=False,
            )
        self.assertEqual(stats["ok"], 3)
        self.assertEqual(stats["failed"], 0)
        self.assertEqual(stats["proxy_retries"], 1)
        self.assertEqual(stats["proxy_lines"], 4)

    def test_batch_max_per_ip_rotation_and_no_retry_after_otp(self):
        import tempfile
        from collections import Counter
        from musepy.batch_runner import run_batch

        calls = []

        def runner(cfg, proxy_alloc=None, state=None):
            calls.append(proxy_alloc.url)

        with tempfile.TemporaryDirectory() as d:
            stats = run_batch(
                {"run_report_dir": d},
                count=4,
                workers=1,
                max_per_ip=2,
                proxy_pool=["1.1.1.1:8000", "2.2.2.2:9000"],
                runner=runner,
                log_dir=d,
                echo=False,
            )
        self.assertEqual(stats["ok"], 4)
        self.assertEqual(stats["ip_switches"], 1)
        self.assertEqual(sorted(Counter(calls).values()), [2, 2])

        def runner_after_otp(cfg, proxy_alloc=None, state=None):
            state["otp_sent"] = True
            raise ConnectionError("connection reset")

        with tempfile.TemporaryDirectory() as d:
            stats = run_batch(
                {"run_report_dir": d},
                count=2,
                workers=2,
                max_per_ip=5,
                proxy_pool=["1.2.3.4:8000"],
                runner=runner_after_otp,
                log_dir=d,
                echo=False,
            )
        self.assertEqual(stats["ok"], 0)
        self.assertEqual(stats["failed"], 2)
        self.assertEqual(stats["proxy_retries"], 0)

    def test_batch_retries_without_pool_before_otp(self):
        import tempfile
        from musepy.batch_runner import run_batch

        calls = []

        def runner(cfg, proxy_alloc=None, state=None):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("send-otp 503: <html><body>timed out</body></html>")
            state["otp_sent"] = True

        with tempfile.TemporaryDirectory() as d:
            stats = run_batch(
                {"run_report_dir": d},
                count=1,
                workers=1,
                runner=runner,
                log_dir=d,
                echo=False,
            )
        self.assertEqual(stats["ok"], 1)
        self.assertEqual(stats["failed"], 0)
        self.assertEqual(stats["proxy_retries"], 1)
        self.assertEqual(len(calls), 2)


def main():
    parser = argparse.ArgumentParser(description="CDK /api/v1/open/claim 测试环境冒烟测试（不实际获取邮箱）")
    parser.add_argument("--offline", action="store_true", help="仅运行本地 Mock 测试环境冒烟，不访问线上接口")
    parser.add_argument("--skip-muse", action="store_true", help="跳过 muse.ai 线上协议探针")
    args, unknown = parser.parse_known_args()

    LiveNonClaimingSmokeTest.run_live = not args.offline
    LiveNonClaimingSmokeTest.run_muse = not args.skip_muse

    print("=== Muse-Auto-Register CDK 冒烟测试 ===")
    print(f"模式: {'离线本地 Mock' if args.offline else '本地 Mock + 线上非提取探针'} | 实际获取邮箱数: 0")

    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    suite.addTests(loader.loadTestsFromTestCase(CdkOpenClaimSmokeTest))
    suite.addTests(loader.loadTestsFromTestCase(ProfileAndProxySyncSmokeTest))
    suite.addTests(loader.loadTestsFromTestCase(RoxyProtocolRegistrationSmokeTest))
    suite.addTests(loader.loadTestsFromTestCase(BatchRunnerSmokeTest))
    suite.addTests(loader.loadTestsFromTestCase(LiveNonClaimingSmokeTest))

    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    print(f"结果: ran={result.testsRun}, failures={len(result.failures)}, errors={len(result.errors)}, skipped={len(result.skipped)} | 实际获取邮箱数: 0")
    sys.exit(0 if result.wasSuccessful() else 1)


if __name__ == "__main__":
    main()
