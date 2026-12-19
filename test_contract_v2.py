"""
契约 v2 本地单测（全离线：本地 mock muse2api / 临时 SQLite，不联网、不真注册、不访问真实代理）

覆盖：
1. 失败隔离：_sync_profile_to_muse2api 内部消化非 Muse2ApiSyncError 异常，Profile 仍可落库；
2. Muse2ApiSync 重试/错误分类：5xx / 200 非 JSON / 409 重试后成功；400/401/403/422 不重试；
   409/5xx 耗尽重试抛错；传输异常可重试；expires 个别非法值跳过；
3. 能力协商：meta v2 → payload 带 extras、invite_sync=false 时不调 invite-sync 且 invite_skipped=True；
   meta 404（旧服务端）→ 不发 extras；require_proxy 警告；
4. probe_exit_ip：必须走代理（proxies 同时给 http/https）、ipify JSON → ifconfig.me 纯文本回退、
   非法 IP 跳过、IPv6 规范化、死代理不直连；
5. 长 TTL 默认 43200（StickyProxyProvider / from_config / batch_runner / config.example.json）
   与 session_id 进程内唯一 + avoid；
6. ProfileStore 旧库迁移（补 exit_ip / proxy_session_id / fingerprint_json 列）与读写往返、
   used_proxy_session_ids、list_pending_sync、IsolatedProfileContext(avoid_sessions=...)；
7. 指纹快照 build_fingerprint（Win32/MacIntel、HeadlessChrome 替换、UA 推导、locale/timezone 映射）；
8. 批量调度：strict_proxy 强制 max_per_ip=1（显式参数优先）、run_report.json 账号维度与失败阶段归类；
9. scripts/resync_muse2api.py：--dry-run 与本地 mock 下的补同步（写回 muse2api_account_id）。
"""

import contextlib
import io
import json
import os
import socket
import tempfile
import threading
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

# 确保本地 127.0.0.1 / localhost 测试请求不走宿主代理
for _env_key in ("NO_PROXY", "no_proxy"):
    _existing = os.environ.get(_env_key, "")
    _parts = [p.strip() for p in _existing.split(",") if p.strip()]
    for _host in ("127.0.0.1", "localhost"):
        if _host not in _parts:
            _parts.append(_host)
    os.environ[_env_key] = ",".join(_parts)

from curl_cffi import requests as cr  # noqa: E402

import example_register  # noqa: E402
from musepy.muse2api_sync import Muse2ApiSync, Muse2ApiSyncError  # noqa: E402
from musepy.profiles import (  # noqa: E402
    AccountProfile,
    IsolatedProfileContext,
    ProfileStore,
    build_fingerprint,
    locale_from_lang,
)
from musepy.proxy_pool import StickyProxyProvider, probe_exit_ip  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))

FULL_FP = {
    "os": "Windows 11",
    "platform": "Win32",
    "ua": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "lang": "ja",
    "locale": "ja-JP",
    "timezone": "Asia/Tokyo",
    "viewport": {"width": 1440, "height": 900},
}

V2_META = {
    "name": "muse2api",
    "version": "1.6.17",
    "contract_version": 2,
    "capabilities": {
        "account_extras": True,
        "idempotent_profile": True,
        "invite_sync": False,
        "leak_check": True,
        "require_proxy": False,
        "fingerprint_emulation": True,
    },
}


# ---------------------------------------------------------------------------
# mock muse2api（可编程：meta / 顺序响应队列 / deduped / invite-sync 状态）
# ---------------------------------------------------------------------------

class MockMuseState:
    def __init__(self):
        self.lock = threading.Lock()
        self.requests = []          # [(method, path, auth, body_or_None)]
        self.meta = None            # None → GET /admin/meta 返回 404（模拟旧服务端）
        self.add_queue = []         # [(status, payload)]  payload 为 dict 或 str（原样文本）
        self.aid = "m2a_acc_01"
        self.deduped = False
        self.invite_sync_status = 200
        self.keepalive_status = 200

    def count(self, method=None, path=None):
        with self.lock:
            return sum(
                1 for r in self.requests
                if (method is None or r[0] == method) and (path is None or r[1] == path)
            )

    def bodies(self, path="/admin/accounts"):
        with self.lock:
            return [r[3] for r in self.requests if r[1] == path and r[3] is not None]

    def paths(self):
        with self.lock:
            return [r[1] for r in self.requests]


class _MockMuseHandler(BaseHTTPRequestHandler):
    state: MockMuseState = None

    def log_message(self, fmt, *args):
        return

    def _send_raw(self, status, raw, content_type="application/json; charset=utf-8"):
        data = raw.encode("utf-8") if isinstance(raw, str) else raw
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if data:
            self.wfile.write(data)

    def _send_json(self, status, payload):
        self._send_raw(status, json.dumps(payload, ensure_ascii=False))

    def _record(self, method, body=None):
        with self.state.lock:
            self.state.requests.append((method, self.path, self.headers.get("Authorization"), body))

    def do_GET(self):
        self._record("GET")
        if self.path == "/admin/meta" and self.state.meta is not None:
            self._send_json(200, self.state.meta)
        else:
            self._send_json(404, {"detail": "Not Found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else ""
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        self._record("POST", body)
        state = self.state
        if self.path == "/admin/accounts":
            with state.lock:
                item = state.add_queue.pop(0) if state.add_queue else None
            if item is not None:
                status, payload = item
                if isinstance(payload, str):
                    self._send_raw(status, payload, "text/html; charset=utf-8")
                else:
                    self._send_json(status, payload)
                return
            resp = {
                "added": [{
                    "id": state.aid,
                    "label": (body or {}).get("label", ""),
                    "cookie_count": 1,
                    "expires_at": 1900000000,
                    "deduped": state.deduped,
                }],
                "count": 1,
                "essential_missing": [],
                "warning": "",
                "contract_version": 2,
                "deduped": state.deduped,
                "isolation": {
                    "ok": True,
                    "exit_ip": (body or {}).get("exit_ip") or None,
                    "ip_conflict_with": None,
                },
            }
            self._send_json(200, resp)
            return
        if self.path.startswith("/admin/accounts/") and self.path.endswith("/keepalive"):
            if state.keepalive_status >= 400:
                self._send_json(state.keepalive_status, {"detail": "keepalive failed"})
            else:
                self._send_json(200, {"ok": True})
            return
        if self.path.startswith("/admin/accounts/") and self.path.endswith("/invite-sync"):
            if state.invite_sync_status == 404:
                self._send_json(404, {"detail": "Not Found"})
            elif state.invite_sync_status >= 400:
                self._send_json(state.invite_sync_status, {"detail": "invite failed"})
            else:
                self._send_json(200, {"redeemed": 1, "auto_filled": 0})
            return
        self._send_json(404, {"detail": "Not Found"})


class MockMuse2ApiTestBase(unittest.TestCase):
    def start_muse(self, state=None):
        state = state or MockMuseState()
        handler = type("BoundMockMuseHandler", (_MockMuseHandler,), {"state": state})
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return state, f"http://127.0.0.1:{srv.server_port}"


# ---------------------------------------------------------------------------
# 1. 失败隔离（R1）
# ---------------------------------------------------------------------------

class SyncFailureIsolationTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"MUSE2API_URL": "", "MUSE2API_KEY": ""})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _profile(self):
        p = AccountProfile(
            profile_id="p-iso-1",
            email="iso@example.test",
            cookies={"hatch_sess": "sess-iso"},
            cookies_exp={"hatch_sess": 1900000000},
            proxy_country="jp",
            proxy_session_id="sid-iso",
            exit_ip="203.0.113.5",
            fingerprint={"os": "Windows", "platform": "Win32"},
        )
        p.extra = {"mailbox": {"provider": "tempmail"}}
        return p

    def test_runtime_error_isolated_and_profile_still_saved(self):
        calls = {}

        class FakeSyncer:
            def __init__(self, url, api_key=""):
                calls["init"] = (url, api_key)

            def sync_account(self, **kwargs):
                calls["kwargs"] = kwargs
                raise RuntimeError("socket hang up")

            def close(self):
                calls["closed"] = True

        cfg = {"muse2api_url": "http://127.0.0.1:9", "muse2api_key": "test-only-key"}
        profile = self._profile()
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as d:
            store = ProfileStore(os.path.join(d, "profiles.sqlite3"))
            with contextlib.redirect_stdout(buf):
                ok, info = example_register._sync_profile_to_muse2api(
                    cfg, profile, profile.cookies, profile.cookies_exp, 3, syncer_cls=FakeSyncer,
                )
            self.assertFalse(ok)
            self.assertEqual(info["account_id"], "")
            self.assertIn("RuntimeError", info["error"])
            self.assertIn("socket hang up", info["error"])
            self.assertEqual(profile.muse2api_account_id, "")
            self.assertIn("socket hang up", profile.extra["muse2api_sync_error"])
            self.assertLessEqual(len(profile.extra["muse2api_sync_error"]), 300)
            self.assertTrue(calls.get("closed"))
            kw = calls["kwargs"]
            self.assertEqual(kw["profile_id"], "p-iso-1")
            self.assertEqual(kw["exit_ip"], "203.0.113.5")
            self.assertEqual(kw["proxy_country"], "jp")
            self.assertEqual(kw["proxy_session_id"], "sid-iso")
            self.assertEqual(kw["fingerprint"], {"os": "Windows", "platform": "Win32"})
            self.assertIs(kw["trigger_keepalive"], False)
            self.assertIs(kw["fill_invite"], False)  # cfg 未设 muse2api_fill_invite → 默认 False
            self.assertEqual(calls["init"][0], "http://127.0.0.1:9")
            # R1 核心：同步异常后 profile_store.save 仍正常落库（不丢已注册 Profile）
            store.save(profile)
            got = store.get("p-iso-1")
            self.assertIsNotNone(got)
            self.assertEqual(got.email, "iso@example.test")
            self.assertIn("socket hang up", got.extra["muse2api_sync_error"])
        self.assertIn("RuntimeError", buf.getvalue())

    def test_sync_error_friendly_message_and_extra(self):
        class FakeSyncer:
            def __init__(self, url, api_key=""):
                pass

            def sync_account(self, **kwargs):
                raise Muse2ApiSyncError(
                    "POST /admin/accounts 400（服务端强制代理模式，缺少有效 proxy）: proxy_required",
                    status_code=400,
                )

            def close(self):
                pass

        cfg = {"muse2api_url": "http://127.0.0.1:9"}
        profile = self._profile()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ok, info = example_register._sync_profile_to_muse2api(
                cfg, profile, profile.cookies, profile.cookies_exp, 3, syncer_cls=FakeSyncer,
            )
        self.assertFalse(ok)
        self.assertIn("proxy_required", info["error"])
        self.assertIn("proxy_required", profile.extra["muse2api_sync_error"])
        self.assertEqual(profile.muse2api_account_id, "")
        out = buf.getvalue()
        self.assertIn("同步到 muse2api 失败", out)
        self.assertIn("proxy_required", out)

    def test_success_writes_account_id_deduped_and_invite_skip(self):
        holder = {}

        class FakeSyncer:
            def __init__(self, url, api_key=""):
                self.closed = False
                holder["s"] = self

            def sync_account(self, **kwargs):
                self.kwargs = kwargs
                return {
                    "account_id": "m2a_42", "added": {}, "deduped": True,
                    "keepalive": None, "keepalive_error": None,
                    "invite": None, "invite_error": None,
                    "invite_skipped": True, "invite_skipped_reason": "unsupported",
                    "meta": {"contract_version": 2},
                }

            def close(self):
                self.closed = True

        profile = self._profile()
        profile.extra["muse2api_sync_error"] = "old error"
        cfg = {"muse2api_url": "http://127.0.0.1:9", "muse2api_fill_invite": True, "muse2api_key": "k"}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ok, info = example_register._sync_profile_to_muse2api(
                cfg, profile, profile.cookies, profile.cookies_exp, 3, syncer_cls=FakeSyncer,
            )
        self.assertTrue(ok)
        self.assertEqual(info["account_id"], "m2a_42")
        self.assertTrue(info["deduped"])
        self.assertTrue(info["invite_skipped"])
        self.assertEqual(info["invite_skipped_reason"], "unsupported")
        self.assertEqual(profile.muse2api_account_id, "m2a_42")
        self.assertNotIn("muse2api_sync_error", profile.extra)  # 成功同步后清掉旧错误
        self.assertTrue(holder["s"].closed)
        self.assertIs(holder["s"].kwargs["fill_invite"], True)  # 显式开启时按 cfg 透传
        out = buf.getvalue()
        self.assertIn("deduped=true", out)
        self.assertIn("跳过（服务端不支持）", out)
        self.assertIn("客户端导入时不调用 keepalive", out)

    def test_skipped_when_not_configured_or_no_cookie(self):
        class BoomSyncer:
            def __init__(self, *a, **k):
                raise AssertionError("未配置 muse2api 时不应构造 syncer")

        profile = self._profile()
        ok, info = example_register._sync_profile_to_muse2api(
            {}, profile, profile.cookies, profile.cookies_exp, 3, syncer_cls=BoomSyncer,
        )
        self.assertFalse(ok)
        self.assertTrue(info["skipped"])
        ok2, info2 = example_register._sync_profile_to_muse2api(
            {"muse2api_url": "http://127.0.0.1:9"}, profile, {}, {}, 3, syncer_cls=BoomSyncer,
        )
        self.assertFalse(ok2)
        self.assertTrue(info2["skipped"])


# ---------------------------------------------------------------------------
# 2. Muse2ApiSync：重试与错误分类（R2）
# ---------------------------------------------------------------------------

class Muse2ApiSyncRetryTest(MockMuse2ApiTestBase):
    def _sync(self, syncer, **over):
        kw = dict(
            label="t@example.test",
            cookies={"hatch_sess": "sess-1"},
            cookies_exp={"hatch_sess": 1900000000},
            fill_invite=False,
        )
        kw.update(over)
        return syncer.sync_account(**kw)

    def test_5xx_retried_then_success(self):
        state, base = self.start_muse()
        state.add_queue = [(500, {"detail": "boom"}), (500, {"detail": "boom2"})]
        syncer = Muse2ApiSync(base, api_key="test-only-key", retry_delays=(0.01, 0.01, 0.01))
        try:
            res = self._sync(syncer)
        finally:
            syncer.close()
        self.assertEqual(res["account_id"], state.aid)
        self.assertEqual(state.count("POST", "/admin/accounts"), 3)
        self.assertEqual(state.count("GET", "/admin/meta"), 1)  # 旧服务端(404)只探测一次
        body = state.bodies()[0]
        self.assertNotIn("contract_version", body)  # meta 不存在 → 不传 v2 extras
        self.assertNotIn("exit_ip", body)

    def test_200_non_json_retried_then_success(self):
        state, base = self.start_muse()
        state.add_queue = [(200, "<html>gateway hiccup</html>")]
        syncer = Muse2ApiSync(base, api_key="k", retry_delays=(0.01, 0.01, 0.01))
        try:
            res = self._sync(syncer)
        finally:
            syncer.close()
        self.assertEqual(res["account_id"], state.aid)
        self.assertEqual(state.count("POST", "/admin/accounts"), 2)

    def test_400_proxy_required_not_retried(self):
        state, base = self.start_muse()
        state.add_queue = [(400, {"detail": "proxy_required: 服务端强制代理模式"})]
        syncer = Muse2ApiSync(base, api_key="test-only-key", retry_delays=(0.01, 0.01, 0.01))
        try:
            with self.assertRaises(Muse2ApiSyncError) as ctx:
                self._sync(syncer)
        finally:
            syncer.close()
        err = ctx.exception
        self.assertEqual(err.status_code, 400)
        self.assertFalse(err.retryable)
        self.assertIn("400", str(err))
        self.assertIn("proxy_required", str(err))
        self.assertNotIn("test-only-key", str(err))  # 错误文案不含密钥
        self.assertEqual(state.count("POST", "/admin/accounts"), 1)

    def test_auth_and_validation_errors_not_retried(self):
        for status in (401, 403, 422):
            with self.subTest(status=status):
                state, base = self.start_muse()
                state.add_queue = [(status, {"detail": "rejected field"})]
                syncer = Muse2ApiSync(base, api_key="test-only-key", retry_delays=(0.01, 0.01, 0.01))
                try:
                    with self.assertRaises(Muse2ApiSyncError) as ctx:
                        self._sync(syncer)
                finally:
                    syncer.close()
                self.assertEqual(ctx.exception.status_code, status)
                self.assertFalse(ctx.exception.retryable)
                self.assertEqual(state.count("POST", "/admin/accounts"), 1)
                self.assertNotIn("test-only-key", str(ctx.exception))

    def test_409_retried_then_success(self):
        state, base = self.start_muse()
        state.add_queue = [
            (409, {"detail": "该 profile_id 对应账号正在执行任务或检测，请稍后再试"}),
            (409, {"detail": "ip_conflict: exit_ip 冲突"}),
        ]
        syncer = Muse2ApiSync(base, api_key="k", retry_delays=(0.01, 0.01, 0.01))
        try:
            res = self._sync(syncer, profile_id="prof-409")
        finally:
            syncer.close()
        self.assertEqual(res["account_id"], state.aid)
        self.assertEqual(state.count("POST", "/admin/accounts"), 3)

    def test_409_exhausted_raises_retryable(self):
        state, base = self.start_muse()
        state.add_queue = [(409, {"detail": "busy"})] * 4
        syncer = Muse2ApiSync(base, api_key="k", retry_delays=(0.01, 0.01, 0.01))
        try:
            with self.assertRaises(Muse2ApiSyncError) as ctx:
                self._sync(syncer)
        finally:
            syncer.close()
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertTrue(ctx.exception.retryable)
        self.assertEqual(state.count("POST", "/admin/accounts"), 4)  # 1 次 + 3 次重试

    def test_5xx_exhausted_raises_retryable(self):
        state, base = self.start_muse()
        state.add_queue = [(502, {"detail": "bad gateway"})] * 4
        syncer = Muse2ApiSync(base, api_key="k", retry_delays=(0.01, 0.01, 0.01))
        try:
            with self.assertRaises(Muse2ApiSyncError) as ctx:
                self._sync(syncer)
        finally:
            syncer.close()
        self.assertEqual(ctx.exception.status_code, 502)
        self.assertTrue(ctx.exception.retryable)
        self.assertEqual(state.count("POST", "/admin/accounts"), 4)

    def test_transport_error_retryable(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        syncer = Muse2ApiSync(f"http://127.0.0.1:{port}", api_key="k", timeout=2, retry_delays=(0.01,))
        try:
            with self.assertRaises(Muse2ApiSyncError) as ctx:
                self._sync(syncer)
        finally:
            syncer.close()
        self.assertTrue(ctx.exception.retryable)
        self.assertIn("请求异常", str(ctx.exception))

    def test_expires_invalid_values_skipped_per_item(self):
        state, base = self.start_muse()
        syncer = Muse2ApiSync(base, api_key="k", retry_delays=(0.01,))
        try:
            res = syncer.sync_account(
                label="t@example.test",
                cookies={"hatch_sess": "s"},
                cookies_exp={"hatch_sess": 1900000000, "bad": "not-int", "none": None, "zero": 0},
                fill_invite=False,
            )
        finally:
            syncer.close()
        self.assertEqual(res["account_id"], state.aid)
        self.assertEqual(state.bodies()[0]["expires"], {"hatch_sess": 1900000000})

    def test_require_proxy_warning_when_proxy_missing(self):
        state, base = self.start_muse()
        state.meta = {
            "contract_version": 2,
            "capabilities": {"account_extras": True, "invite_sync": False, "require_proxy": True},
        }
        syncer = Muse2ApiSync(base, api_key="k", retry_delays=(0.01,))
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                self._sync(syncer)
        finally:
            syncer.close()
        out = buf.getvalue()
        self.assertIn("require_proxy", out)
        self.assertIn("proxy_required", out)
        body = state.bodies()[0]
        self.assertNotIn("proxy", body)
        self.assertNotIn("exit_ip", body)  # 空值不传
        self.assertEqual(body["contract_version"], 2)


# ---------------------------------------------------------------------------
# 3. 契约 v2 能力协商与幂等（R2）
# ---------------------------------------------------------------------------

class Muse2ApiContractV2Test(MockMuse2ApiTestBase):
    def test_meta_v2_payload_extras_invite_skipped_and_meta_cached(self):
        state, base = self.start_muse()
        state.meta = dict(V2_META)
        state.deduped = True
        syncer = Muse2ApiSync(base, api_key="test-only-key", retry_delays=(0.01,))
        try:
            res = syncer.sync_account(
                label="v2@example.test",
                cookies={"hatch_sess": "sess-v2"},
                cookies_exp={"hatch_sess": 1900000000},
                proxy={"server": "http://geo.iproyal.com:12321", "username": "u", "password": "p"},
                registered_at=1700000000,
                own_invite_code="INV2",
                profile_id="prof-v2",
                trigger_keepalive=False,
                fill_invite=True,  # 服务端 invite_sync=false → 必须跳过
                invite_max_count=3,
                exit_ip="203.0.113.7",
                proxy_country="jp",
                proxy_session_id="sid-v2",
                fingerprint=dict(FULL_FP, tz=""),  # 空 tz 应被剔除
            )
            # 第二次调用：验证 meta 缓存在实例上（不再 GET /admin/meta）
            res2 = syncer.sync_account(
                label="v2b@example.test", cookies={"hatch_sess": "s2"},
                fill_invite=True, profile_id="prof-v2b",
            )
        finally:
            syncer.close()

        self.assertEqual(res["account_id"], state.aid)
        self.assertTrue(res["deduped"])
        self.assertTrue(res["invite_skipped"])
        self.assertEqual(res["invite_skipped_reason"], "unsupported")
        self.assertIsNone(res["invite"])
        self.assertIsNone(res["invite_error"])
        self.assertFalse(res2["invite_skipped"] is False and res2["invite"] is not None)
        self.assertEqual(state.count("GET", "/admin/meta"), 1)
        self.assertEqual(state.count("POST", "/admin/accounts"), 2)
        paths = state.paths()
        self.assertFalse(any(p.endswith("/invite-sync") for p in paths))
        self.assertFalse(any(p.endswith("/keepalive") for p in paths))

        meta_req = [r for r in state.requests if r[1] == "/admin/meta"][0]
        self.assertEqual(meta_req[2], "Bearer test-only-key")

        body = state.bodies()[0]
        self.assertEqual(body["contract_version"], 2)
        self.assertEqual(body["profile_id"], "prof-v2")
        self.assertEqual(body["registered_at"], 1700000000)
        self.assertEqual(body["own_invite_code"], "INV2")
        self.assertEqual(body["invite_max_count"], 3)
        self.assertEqual(body["exit_ip"], "203.0.113.7")
        self.assertEqual(body["proxy_country"], "jp")
        self.assertEqual(body["proxy_session_id"], "sid-v2")
        self.assertEqual(body["fingerprint"], FULL_FP)
        self.assertNotIn("tz", body["fingerprint"])
        self.assertEqual(body["proxy"]["server"], "http://geo.iproyal.com:12321")

        # 第二条：v2 extras 只在非空时携带
        body2 = state.bodies()[1]
        self.assertEqual(body2["contract_version"], 2)
        self.assertEqual(body2["profile_id"], "prof-v2b")
        for key in ("exit_ip", "proxy_country", "proxy_session_id", "fingerprint", "proxy",
                    "registered_at", "own_invite_code", "invite_max_count"):
            self.assertNotIn(key, body2)

    def test_meta_contract_version_only_and_fill_invite_false_disabled(self):
        state, base = self.start_muse()
        state.meta = {"contract_version": 2, "capabilities": {}}
        syncer = Muse2ApiSync(base, api_key="k", retry_delays=(0.01,))
        try:
            res = syncer.sync_account(
                label="v2c@example.test", cookies={"hatch_sess": "s"},
                exit_ip="198.51.100.9", fill_invite=False, profile_id="prof-v2c",
            )
        finally:
            syncer.close()
        body = state.bodies()[0]
        self.assertEqual(body["contract_version"], 2)  # contract_version>=2 即发 extras
        self.assertEqual(body["exit_ip"], "198.51.100.9")
        self.assertTrue(res["invite_skipped"])
        self.assertEqual(res["invite_skipped_reason"], "disabled")
        self.assertFalse(any(p.endswith("/invite-sync") for p in state.paths()))

    def test_meta_404_old_server_v1_fallback(self):
        state, base = self.start_muse()  # meta=None → GET /admin/meta 404
        syncer = Muse2ApiSync(base, api_key="k", retry_delays=(0.01,))
        try:
            res = syncer.sync_account(
                label="old@example.test", cookies={"hatch_sess": "s"},
                registered_at=1700000000, own_invite_code="INV", profile_id="prof-old",
                fill_invite=True, invite_max_count=2,
                exit_ip="203.0.113.9", proxy_country="jp", proxy_session_id="sid-old",
                fingerprint=FULL_FP,
            )
        finally:
            syncer.close()
        body = state.bodies()[0]
        for key in ("contract_version", "exit_ip", "proxy_country", "proxy_session_id", "fingerprint"):
            self.assertNotIn(key, body)
        self.assertEqual(body["profile_id"], "prof-old")
        self.assertEqual(body["own_invite_code"], "INV")
        self.assertEqual(body["invite_max_count"], 2)
        # 旧服务端（无 meta）：fill_invite=True 时仍调用 invite-sync（容忍 404）
        self.assertEqual(state.count("POST", "/admin/accounts/m2a_acc_01/invite-sync"), 1)
        self.assertFalse(res["invite_skipped"])
        self.assertEqual(res["invite"], {"redeemed": 1, "auto_filled": 0})
        self.assertIsNone(res["invite_error"])
        self.assertFalse(res["deduped"])

    def test_invite_sync_true_called_when_fill_invite(self):
        state, base = self.start_muse()
        state.meta = {
            "contract_version": 2,
            "capabilities": {"account_extras": True, "invite_sync": True},
        }
        syncer = Muse2ApiSync(base, api_key="k", retry_delays=(0.01,))
        try:
            res = syncer.sync_account(
                label="inv@example.test", cookies={"hatch_sess": "s"},
                fill_invite=True, profile_id="prof-inv",
            )
        finally:
            syncer.close()
        self.assertEqual(state.count("POST", "/admin/accounts/m2a_acc_01/invite-sync"), 1)
        self.assertFalse(res["invite_skipped"])
        self.assertEqual(res["invite"], {"redeemed": 1, "auto_filled": 0})


# ---------------------------------------------------------------------------
# 4. probe_exit_ip（R3）
# ---------------------------------------------------------------------------

class _FakeResp:
    def __init__(self, status_code=200, text=""):
        self.status_code = status_code
        self.text = text


class ProbeExitIpTest(unittest.TestCase):
    def test_json_fail_then_text_fallback_with_proxy_kwarg(self):
        calls = []

        def fake_get(url, **kwargs):
            calls.append((url, kwargs))
            if "ipify" in url:
                return _FakeResp(500, "err")
            return _FakeResp(200, "198.51.100.7\n")

        with mock.patch("curl_cffi.requests.get", side_effect=fake_get):
            ip = probe_exit_ip({"server": "http://127.0.0.1:18080", "username": "user", "password": "p@ss"})
        self.assertEqual(ip, "198.51.100.7")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], "https://api.ipify.org?format=json")
        self.assertEqual(calls[1][0], "https://ifconfig.me/ip")
        expected = "http://user:p%40ss@127.0.0.1:18080"
        for _, kw in calls:
            self.assertEqual(kw["proxies"], {"http": expected, "https": expected})
            self.assertEqual(kw["timeout"], 15)

    def test_json_ip_success(self):
        def fake_get(url, **kwargs):
            return _FakeResp(200, '{"ip": "203.0.113.9"}')

        with mock.patch("curl_cffi.requests.get", side_effect=fake_get):
            self.assertEqual(probe_exit_ip("http://user:pass@127.0.0.1:18080"), "203.0.113.9")

    def test_exception_then_success(self):
        def fake_get(url, **kwargs):
            if "ipify" in url:
                raise RuntimeError("timeout")
            return _FakeResp(200, "198.51.100.8")

        with mock.patch("curl_cffi.requests.get", side_effect=fake_get):
            self.assertEqual(probe_exit_ip("http://127.0.0.1:18080"), "198.51.100.8")

    def test_invalid_ip_skipped_returns_empty(self):
        def fake_get(url, **kwargs):
            if "ipify" in url:
                return _FakeResp(200, '{"ip": "not-an-ip"}')
            return _FakeResp(200, "garbage value")

        with mock.patch("curl_cffi.requests.get", side_effect=fake_get):
            self.assertEqual(probe_exit_ip("http://127.0.0.1:18080"), "")

    def test_ipv6_canonicalized(self):
        def fake_get(url, **kwargs):
            return _FakeResp(200, '{"ip": "2001:0db8:0000:0000:0000:0000:0000:0001"}')

        with mock.patch("curl_cffi.requests.get", side_effect=fake_get):
            self.assertEqual(probe_exit_ip("http://127.0.0.1:18080"), "2001:db8::1")

    def test_empty_proxy_never_requests(self):
        with mock.patch("curl_cffi.requests.get", side_effect=AssertionError("不应发起请求")):
            self.assertEqual(probe_exit_ip(""), "")
            self.assertEqual(probe_exit_ip({}), "")
            self.assertEqual(probe_exit_ip({"username": "u"}), "")
            self.assertEqual(probe_exit_ip(None), "")

    def test_dead_proxy_no_direct_connection(self):
        import urllib.request

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                raw = b'{"ip": "203.0.113.77"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        url = f"http://127.0.0.1:{srv.server_port}/ip"

        # 先证明：不走代理直连该 URL 能拿到有效 IP
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=5) as resp:
            body = resp.read().decode("utf-8")
        self.assertIn("203.0.113.77", body)

        # 再证明：给出死代理时 probe_exit_ip 返回 ""（没有绕过代理直连）
        with mock.patch.dict(os.environ, {"NO_PROXY": "", "no_proxy": ""}):
            ip = probe_exit_ip("http://127.0.0.1:1", timeout=3, urls=[url])
        self.assertEqual(ip, "")


# ---------------------------------------------------------------------------
# 5. 长 TTL 与 session 唯一性（R3）
# ---------------------------------------------------------------------------

class ProxyTtlAndSessionTest(unittest.TestCase):
    def setUp(self):
        from musepy.proxy_pool import reset_issued_sessions
        reset_issued_sessions()
        self.addCleanup(reset_issued_sessions)

    def test_default_ttl_43200_everywhere(self):
        from musepy.proxy_pool import DEFAULT_PROXY_TTL_MINUTES
        from musepy.batch_runner import allocation_from_url

        self.assertEqual(DEFAULT_PROXY_TTL_MINUTES, 43200)
        provider = StickyProxyProvider(provider="iproyal", username="u", password="p", country="jp")
        self.assertEqual(provider.ttl_minutes, 43200)
        alloc = provider.allocate()
        self.assertIn("lifetime-43200m", alloc.url)
        self.assertEqual(alloc.ttl_minutes, 43200)

        with mock.patch.dict(os.environ, {"PROXY_TTL_MINUTES": ""}):
            p2 = StickyProxyProvider.from_config(
                {"proxy_provider": "iproyal", "proxy_username": "u", "proxy_password": "p"})
            self.assertEqual(p2.ttl_minutes, 43200)
        with mock.patch.dict(os.environ, {"PROXY_TTL_MINUTES": "600"}):
            p3 = StickyProxyProvider.from_config(
                {"proxy_provider": "iproyal", "proxy_username": "u", "proxy_password": "p"})
            self.assertEqual(p3.ttl_minutes, 600)
            p4 = StickyProxyProvider.from_config(
                {"proxy_provider": "iproyal", "proxy_username": "u", "proxy_password": "p",
                 "proxy_ttl_minutes": 900})
            self.assertEqual(p4.ttl_minutes, 900)  # cfg 优先于环境变量

        alloc2 = allocation_from_url("http://u:p@1.2.3.4:8000")
        self.assertEqual(alloc2.ttl_minutes, 43200)

    def test_config_example_defaults(self):
        with open(os.path.join(REPO_ROOT, "config.example.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertEqual(cfg["proxy_ttl_minutes"], 43200)
        self.assertIs(cfg["muse2api_fill_invite"], False)
        self.assertIs(cfg["strict_proxy"], True)
        self.assertIn("run_report_dir", cfg)

    def test_session_ids_unique_in_process(self):
        provider = StickyProxyProvider(template="http://u:p@127.0.0.1:8000?sid={session}", country="jp")
        ids = [provider.allocate().session_id for _ in range(200)]
        self.assertEqual(len(set(ids)), 200)
        self.assertTrue(all(len(x) == 12 for x in ids))

        with mock.patch(
            "musepy.proxy_pool.secrets.token_hex",
            side_effect=["aaaaaa", "aaaaaa", "bbbbbb", "aaaaaa", "cccccc"],
        ):
            a = provider.allocate()
            b = provider.allocate()
            c = provider.allocate()
        self.assertEqual([a.session_id, b.session_id, c.session_id],
                         ["aaaaaa", "bbbbbb", "cccccc"])

        with mock.patch("musepy.proxy_pool.secrets.token_hex", side_effect=["dddddd", "eeeeee"]):
            alloc = provider.allocate(avoid={"dddddd"})
        self.assertEqual(alloc.session_id, "eeeeee")

    def test_explicit_session_and_template_unchanged(self):
        provider = StickyProxyProvider(template="http://u:p@127.0.0.1:8000?sid={session}", country="jp")
        alloc = provider.allocate(session_id="abc123", country="us", ttl_minutes=600)
        self.assertEqual(alloc.session_id, "abc123")
        self.assertIn("sid=abc123", alloc.url)

        p2 = StickyProxyProvider(provider="iproyal", username="u", password="p")
        a2 = p2.allocate(session_id="s1", country="jp", ttl_minutes=43200)
        self.assertEqual(
            a2.url,
            "http://u:p_country-jp_session-s1_lifetime-43200m@geo.iproyal.com:12321",
        )
        self.assertEqual(
            a2.to_muse2api_proxy(),
            {
                "server": "http://geo.iproyal.com:12321",
                "username": "u",
                "password": "p_country-jp_session-s1_lifetime-43200m",
            },
        )


# ---------------------------------------------------------------------------
# 6. ProfileStore 旧库迁移与新列往返（R3）
# ---------------------------------------------------------------------------

class ProfileStoreV2MigrationTest(unittest.TestCase):
    def _fresh_store(self, d):
        return ProfileStore(os.path.join(d, "profiles.sqlite3"))

    def test_legacy_db_adds_new_columns_and_roundtrip(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "profiles.sqlite3")
            conn = sqlite3.connect(db)
            conn.execute(
                """
                CREATE TABLE profiles (
                    profile_id TEXT PRIMARY KEY,
                    email TEXT NOT NULL DEFAULT '',
                    account_id TEXT NOT NULL DEFAULT '',
                    muse2api_account_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'created',
                    driver TEXT NOT NULL DEFAULT '',
                    roxy_profile_id TEXT NOT NULL DEFAULT '',
                    browser_status TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL DEFAULT 0,
                    data_json TEXT NOT NULL
                )
                """
            )
            old_data = {
                "profile_id": "old1", "email": "old@example.test", "status": "active",
                "proxy_session_id": "sid-old", "cookies": {"hatch_sess": "old-sess"},
            }
            conn.execute(
                "INSERT INTO profiles (profile_id, email, status, created_at, updated_at, data_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("old1", "old@example.test", "active", 100, 100, json.dumps(old_data)),
            )
            conn.commit()
            conn.close()

            store = ProfileStore(db)
            with closing(store._connect()) as c2:
                cols = {row[1] for row in c2.execute("PRAGMA table_info(profiles)").fetchall()}
            self.assertTrue({"exit_ip", "proxy_session_id", "fingerprint_json"}.issubset(cols))

            old = store.get("old1")
            self.assertEqual(old.email, "old@example.test")
            self.assertEqual(old.exit_ip, "")
            self.assertEqual(old.fingerprint, {})
            self.assertEqual(old.proxy_session_id, "sid-old")  # 旧 data_json 里的值仍可读
            self.assertEqual(old.cookies, {"hatch_sess": "old-sess"})

            newp = AccountProfile(
                profile_id="new1", email="new@example.test", exit_ip="203.0.113.10",
                proxy_session_id="sid-new", fingerprint=FULL_FP, cookies={"hatch_sess": "new"},
            )
            store.save(newp)
            got = store.get("new1")
            self.assertEqual(got.exit_ip, "203.0.113.10")
            self.assertEqual(got.fingerprint, FULL_FP)
            self.assertEqual(got.proxy_session_id, "sid-new")

            with closing(store._connect()) as c2:
                row = c2.execute(
                    "SELECT exit_ip, proxy_session_id, fingerprint_json FROM profiles WHERE profile_id='new1'"
                ).fetchone()
            self.assertEqual(row["exit_ip"], "203.0.113.10")
            self.assertEqual(row["proxy_session_id"], "sid-new")
            self.assertEqual(json.loads(row["fingerprint_json"]), FULL_FP)

            got2 = store.get("new@example.test")
            self.assertEqual(got2.exit_ip, "203.0.113.10")
            self.assertEqual(store.used_proxy_session_ids(), {"sid-old", "sid-new"})
            listed = store.list_profiles(limit=10)
            by_id = {p.profile_id: p for p in listed}
            self.assertEqual(by_id["new1"].exit_ip, "203.0.113.10")

    def test_list_pending_sync(self):
        with tempfile.TemporaryDirectory() as d:
            store = self._fresh_store(d)
            store.save(AccountProfile(profile_id="p1", email="p1@example.test",
                                      cookies={"hatch_sess": "x"}, created_at=1000))
            store.save(AccountProfile(profile_id="p2", email="p2@example.test",
                                      cookies={"hatch_sess": "y"},
                                      muse2api_account_id="m2a_1", created_at=900))
            store.save(AccountProfile(profile_id="p3", email="p3@example.test",
                                      cookies={}, created_at=800))
            store.save(AccountProfile(profile_id="p4", email="p4@example.test",
                                      cookies={"hatch_sess": "z"}, created_at=1100))
            pend = store.list_pending_sync()
            self.assertEqual([p.profile_id for p in pend], ["p1", "p4"])  # created_at 升序
            self.assertEqual(len(store.list_pending_sync(limit=1)), 1)

    def test_isolated_context_passes_avoid_sessions(self):
        provider = StickyProxyProvider(template="http://u:p@127.0.0.1:8000?sid={session}", country="jp")
        calls = {}
        orig = provider.allocate

        def spy(*args, **kwargs):
            calls["kwargs"] = kwargs
            return orig(*args, **kwargs)

        with mock.patch.object(provider, "allocate", side_effect=spy):
            with IsolatedProfileContext(
                proxy_provider=provider, country="jp", lang="ja",
                impersonate="chrome131", avoid_sessions={"sid-used"},
            ) as pctx:
                prof = pctx.profile
        self.assertEqual(calls["kwargs"].get("avoid"), {"sid-used"})
        self.assertNotEqual(prof.proxy_session_id, "sid-used")


# ---------------------------------------------------------------------------
# 7. 指纹快照（R3）
# ---------------------------------------------------------------------------

class FingerprintSnapshotTest(unittest.TestCase):
    def test_windows_roxy_ua_kept(self):
        ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36")
        fp = build_fingerprint(os_name="Windows 11", user_agent=ua,
                               impersonate="chrome131", lang="ja", country="jp")
        self.assertEqual(set(fp.keys()),
                         {"os", "platform", "ua", "lang", "locale", "timezone", "viewport"})
        self.assertEqual(fp["os"], "Windows 11")
        self.assertEqual(fp["platform"], "Win32")
        self.assertEqual(fp["ua"], ua)
        self.assertEqual(fp["lang"], "ja")
        self.assertEqual(fp["locale"], "ja-JP")
        self.assertEqual(fp["timezone"], "Asia/Tokyo")
        self.assertEqual(fp["viewport"], {"width": 1440, "height": 900})

    def test_headless_user_agent_replaced(self):
        ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) HeadlessChrome/152.0.0.0 Safari/537.36")
        fp = build_fingerprint(os_name="Windows 10", user_agent=ua, lang="en", country="us")
        self.assertNotIn("HeadlessChrome", fp["ua"])
        self.assertIn("Chrome/152.0.0.0", fp["ua"])
        self.assertEqual(fp["platform"], "Win32")
        self.assertEqual(fp["locale"], "en-US")
        self.assertEqual(fp["timezone"], "America/Los_Angeles")

    def test_macos_derived_ua(self):
        fp = build_fingerprint(os_name="macOS", user_agent="", impersonate="chrome124",
                               lang="zh", country="gb")
        self.assertEqual(fp["platform"], "MacIntel")
        self.assertIn("Macintosh; Intel Mac OS X 10_15_7", fp["ua"])
        self.assertIn("Chrome/124.0.0.0", fp["ua"])
        self.assertEqual(fp["locale"], "zh-CN")
        self.assertEqual(fp["timezone"], "Europe/London")

    def test_empty_os_defaults_windows_and_ua_derived(self):
        fp = build_fingerprint(os_name="", user_agent="", impersonate="chrome131",
                               lang="ja", country="jp")
        self.assertEqual(fp["os"], "Windows")
        self.assertEqual(fp["platform"], "Win32")
        self.assertIn("Windows NT 10.0; Win64; x64", fp["ua"])
        self.assertIn("Chrome/131.0.0.0", fp["ua"])

    def test_timezone_and_locale_mappings(self):
        cases = {
            "us": "America/Los_Angeles", "gb": "Europe/London", "de": "Europe/Berlin",
            "kr": "Asia/Seoul", "sg": "Asia/Singapore", "hk": "Asia/Hong_Kong",
            "tw": "Asia/Taipei", "ca": "America/Toronto", "au": "Australia/Sydney",
            "jp": "Asia/Tokyo", "zz": "Asia/Tokyo", "": "Asia/Tokyo",
        }
        for cc, tz in cases.items():
            with self.subTest(country=cc):
                self.assertEqual(build_fingerprint(country=cc)["timezone"], tz)
        self.assertEqual(locale_from_lang("ja"), "ja-JP")
        self.assertEqual(locale_from_lang("en"), "en-US")
        self.assertEqual(locale_from_lang("zh-CN"), "zh-CN")
        self.assertEqual(locale_from_lang("ko"), "ko-KR")
        self.assertEqual(locale_from_lang("th"), "th-TH")

    def test_viewport_override(self):
        fp = build_fingerprint(viewport={"width": 1280, "height": 720})
        self.assertEqual(fp["viewport"], {"width": 1280, "height": 720})
        fp2 = build_fingerprint(viewport={"width": 800})
        self.assertEqual(fp2["viewport"], {"width": 800, "height": 900})


# ---------------------------------------------------------------------------
# 8. 批量调度：strict_proxy 与 run_report.json（R4）
# ---------------------------------------------------------------------------

class BatchStrictAndReportTest(unittest.TestCase):
    def test_strict_proxy_forces_max_per_ip_1(self):
        from musepy.batch_runner import run_batch

        def runner(cfg, proxy_alloc=None, state=None):
            state["stage"] = "done"

        with tempfile.TemporaryDirectory() as d:
            s_strict = run_batch(
                {"strict_proxy": True, "run_report_dir": d}, count=1, workers=1,
                proxy_pool=["1.1.1.1:8000", "2.2.2.2:9000"], runner=runner, log_dir=d, echo=False,
            )
            s_explicit = run_batch(
                {"strict_proxy": True, "run_report_dir": d}, count=1, workers=1, max_per_ip=3,
                proxy_pool=["1.1.1.1:8000"], runner=runner, log_dir=d, echo=False,
            )
            s_nonstrict = run_batch(
                {"run_report_dir": d}, count=1, workers=1,
                proxy_pool=["1.1.1.1:8000"], runner=runner, log_dir=d, echo=False,
            )
            s_batch_cfg = run_batch(
                {"batch_max_per_ip": 4, "run_report_dir": d}, count=1, workers=1,
                proxy_pool=["1.1.1.1:8000"], runner=runner, log_dir=d, echo=False,
            )
            self.assertTrue(s_strict["run_report"].endswith("run_report.json"))
            self.assertTrue(os.path.isfile(s_strict["run_report"]))
        self.assertEqual(s_strict["max_per_ip"], 1)
        self.assertTrue(s_strict["strict_proxy"])
        self.assertEqual(s_explicit["max_per_ip"], 3)
        self.assertEqual(s_nonstrict["max_per_ip"], 6)
        self.assertFalse(s_nonstrict["strict_proxy"])
        self.assertEqual(s_batch_cfg["max_per_ip"], 4)

    def test_run_report_accounts_and_failure_stage(self):
        from musepy.batch_runner import run_batch

        calls = {"n": 0}

        def runner(cfg, proxy_alloc=None, state=None):
            calls["n"] += 1
            n = calls["n"]
            if n == 1:
                state["profile_id"] = "prof-1"
                state["email"] = "ok@example.test"
                state["exit_ip"] = "203.0.113.21"
                state["muse2api_account_id"] = "m2a_1"
                state["sync_ok"] = True
                state["stage"] = "done"
                state["otp_sent"] = True
            elif n == 2:
                state["profile_id"] = "prof-2"
                state["email"] = "fail@example.test"
                state["stage"] = "wait_otp"
                state["otp_sent"] = True
                raise RuntimeError("otp 未收到（180s 内无邮件）")
            else:
                state["profile_id"] = "prof-3"
                state["email"] = "syncfail@example.test"
                state["exit_ip"] = "203.0.113.22"
                state["sync_ok"] = False
                state["sync_error"] = "POST /admin/accounts 500: boom"
                state["stage"] = "done"
                state["otp_sent"] = True

        with tempfile.TemporaryDirectory() as d:
            stats = run_batch(
                {"strict_proxy": True, "run_report_dir": d}, count=3, workers=1,
                runner=runner, log_dir=d, echo=False,
            )
            with open(os.path.join(d, "run_report.json"), encoding="utf-8") as f:
                report = json.load(f)
        self.assertEqual(stats["ok"], 2)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(report["count"], 3)
        self.assertIs(report["strict_proxy"], True)
        self.assertEqual(report["max_per_ip"], 1)
        self.assertEqual(report["stats"]["ok"], 2)
        self.assertEqual(report["stats"]["failed"], 1)
        accounts = report["accounts"]
        self.assertEqual(len(accounts), 3)
        a1, a2, a3 = accounts
        self.assertEqual(a1["status"], "success")
        self.assertEqual(a1["failure_stage"], "")
        self.assertEqual(a1["profile_id"], "prof-1")
        self.assertEqual(a1["email"], "ok@example.test")
        self.assertEqual(a1["muse2api_account_id"], "m2a_1")
        self.assertEqual(a1["exit_ip"], "203.0.113.21")
        self.assertIs(a1["sync_ok"], True)
        self.assertEqual(a2["status"], "failed")
        self.assertEqual(a2["failure_stage"], "otp")
        self.assertEqual(a2["profile_id"], "prof-2")
        self.assertIn("otp 未收到", a2["error"])
        self.assertEqual(a3["status"], "success")
        self.assertEqual(a3["failure_stage"], "sync")
        self.assertIs(a3["sync_ok"], False)
        self.assertIn("500", a3["sync_error"])
        self.assertEqual(a3["profile_id"], "prof-3")

    def test_failure_stage_proxy_and_register(self):
        from musepy.batch_runner import run_batch

        def runner_proxy(cfg, proxy_alloc=None, state=None):
            state["stage"] = "send_otp"
            raise ConnectionError("curl: (28) timed out")

        def runner_register(cfg, proxy_alloc=None, state=None):
            state["stage"] = "register"
            raise RuntimeError("confirm-otp 403")

        with tempfile.TemporaryDirectory() as d:
            run_batch({"run_report_dir": d}, count=1, workers=1, runner=runner_proxy,
                      log_dir=d, max_retries=0, echo=False)
            with open(os.path.join(d, "run_report.json"), encoding="utf-8") as f:
                acc = json.load(f)["accounts"][0]
        self.assertEqual(acc["status"], "transport_error")
        self.assertEqual(acc["failure_stage"], "proxy")

        with tempfile.TemporaryDirectory() as d:
            run_batch({"run_report_dir": d}, count=1, workers=1, runner=runner_register,
                      log_dir=d, echo=False)
            with open(os.path.join(d, "run_report.json"), encoding="utf-8") as f:
                acc2 = json.load(f)["accounts"][0]
        self.assertEqual(acc2["status"], "failed")
        self.assertEqual(acc2["failure_stage"], "register")

    def test_classify_failure_stage_unit(self):
        from musepy.batch_runner import _classify_failure_stage
        self.assertEqual(_classify_failure_stage({"stage": "init"}, "ConnectionError: x", True), "proxy")
        self.assertEqual(_classify_failure_stage({"stage": "send_otp"}, "RuntimeError: x", False), "otp")
        self.assertEqual(_classify_failure_stage({"stage": "wait_otp"}, "RuntimeError: x", False), "otp")
        self.assertEqual(_classify_failure_stage({"stage": "register"}, "RuntimeError: x", False), "register")
        self.assertEqual(_classify_failure_stage({"stage": "pre_send"}, "RuntimeError: x", False), "register")
        self.assertEqual(_classify_failure_stage({"stage": "sync"}, "Muse2ApiSyncError: x", False), "sync")
        self.assertEqual(_classify_failure_stage({"stage": "init"}, "RuntimeError: muse2api 500", False), "sync")
        self.assertEqual(_classify_failure_stage({"stage": "init"}, "RuntimeError: roxy connect failed", False), "proxy")
        self.assertEqual(_classify_failure_stage({"stage": "init"}, "RuntimeError: something", False), "other")


# ---------------------------------------------------------------------------
# 9. scripts/resync_muse2api.py（R6）
# ---------------------------------------------------------------------------

def _load_resync_module():
    import importlib.util
    path = os.path.join(REPO_ROOT, "scripts", "resync_muse2api.py")
    spec = importlib.util.spec_from_file_location("resync_muse2api_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ResyncScriptTest(MockMuse2ApiTestBase):
    def _seed(self, d, db):
        store = ProfileStore(db)
        store.save(AccountProfile(
            profile_id="p-pending", email="pending@example.test",
            cookies={"hatch_sess": "sess-pending"}, cookies_exp={"hatch_sess": 1900000000},
            proxy_dict={"server": "http://127.0.0.1:18080", "username": "u", "password": "p"},
            proxy_country="jp", proxy_session_id="sid-pending", exit_ip="203.0.113.30",
            own_invite_code="INV9", created_at=1700000000,
            fingerprint={"os": "Windows", "platform": "Win32"}, extra={"invite_max_count": 3},
        ))
        store.save(AccountProfile(
            profile_id="p-done", email="done@example.test",
            cookies={"hatch_sess": "sess-done"}, muse2api_account_id="m2a_exists",
        ))
        store.save(AccountProfile(
            profile_id="p-nocookie", email="nocookie@example.test", cookies={},
        ))
        cfg_path = os.path.join(d, "config.json")
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump({"muse2api_url": "", "muse2api_key": "test-only-key",
                       "profile_db_path": db, "sync_proxy_to_muse2api": True}, f)
        return cfg_path

    def test_dry_run_and_resync_v1_fallback(self):
        state, base = self.start_muse()  # meta 404 → 旧服务端 v1 回退
        state.aid = "m2a_resync_1"
        mod = _load_resync_module()
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "profiles.sqlite3")
            cfg_path = self._seed(d, db)
            with open(cfg_path, encoding="utf-8") as f:
                cfg = json.load(f)
            cfg["muse2api_url"] = base
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_dry = mod.main(["--config", cfg_path, "--dry-run", "--delay", "0"])
            self.assertEqual(rc_dry, 0)
            self.assertIn("dry-run", buf.getvalue())
            self.assertIn("p-pending", buf.getvalue())
            self.assertNotIn("p-done", buf.getvalue())
            self.assertNotIn("p-nocookie", buf.getvalue())
            self.assertEqual(state.count("POST", "/admin/accounts"), 0)
            self.assertEqual(ProfileStore(db).get("p-pending").muse2api_account_id, "")

            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc = mod.main(["--config", cfg_path, "--delay", "0"])
            self.assertEqual(rc, 0)
            got = ProfileStore(db).get("p-pending")
            self.assertEqual(got.muse2api_account_id, "m2a_resync_1")
            self.assertEqual(ProfileStore(db).get("p-done").muse2api_account_id, "m2a_exists")

            bodies = state.bodies()
            self.assertEqual(len(bodies), 1)
            b = bodies[0]
            self.assertEqual(b["profile_id"], "p-pending")
            self.assertEqual(b["label"], "pending@example.test")
            self.assertEqual(b["own_invite_code"], "INV9")
            self.assertEqual(b["registered_at"], 1700000000)
            self.assertEqual(b["invite_max_count"], 3)
            self.assertEqual(b["proxy"]["server"], "http://127.0.0.1:18080")
            self.assertEqual(b["cookies"], {"hatch_sess": "sess-pending"})
            self.assertEqual(b["expires"], {"hatch_sess": 1900000000})
            self.assertNotIn("contract_version", b)  # 旧服务端（meta 404）不传 extras
            # fill_invite=False → 不调用 invite-sync
            self.assertEqual(state.count("POST", "/admin/accounts/m2a_resync_1/invite-sync"), 0)
            # 二次运行：已无待同步项
            buf3 = io.StringIO()
            with contextlib.redirect_stdout(buf3):
                rc2 = mod.main(["--config", cfg_path, "--delay", "0"])
            self.assertEqual(rc2, 0)
            self.assertEqual(state.count("POST", "/admin/accounts"), 1)

    def test_resync_sends_v2_extras_and_limit(self):
        state, base = self.start_muse()
        state.meta = dict(V2_META)
        state.aid = "m2a_resync_v2"
        mod = _load_resync_module()
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "profiles.sqlite3")
            store = ProfileStore(db)
            for i in (1, 2):
                store.save(AccountProfile(
                    profile_id=f"v2-p{i}", email=f"v2p{i}@example.test",
                    cookies={"hatch_sess": f"sess-v2-{i}"},
                    proxy_country="us", proxy_session_id=f"sid-v2-{i}", exit_ip=f"203.0.113.4{i}",
                    fingerprint=FULL_FP, created_at=1700000000 + i,
                ))
            cfg_path = os.path.join(d, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"muse2api_url": base, "muse2api_key": "test-only-key",
                           "profile_db_path": db, "sync_proxy_to_muse2api": True}, f)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = mod.main(["--config", cfg_path, "--limit", "1", "--delay", "0"])
            self.assertEqual(rc, 0)
            self.assertEqual(state.count("POST", "/admin/accounts"), 1)
            self.assertEqual(store.get("v2-p1").muse2api_account_id, "m2a_resync_v2")
            self.assertEqual(store.get("v2-p2").muse2api_account_id, "")  # --limit 1 只处理第一条
            b = state.bodies()[0]
            self.assertEqual(b["contract_version"], 2)
            self.assertEqual(b["profile_id"], "v2-p1")
            self.assertEqual(b["exit_ip"], "203.0.113.41")
            self.assertEqual(b["proxy_country"], "us")
            self.assertEqual(b["proxy_session_id"], "sid-v2-1")
            self.assertEqual(b["fingerprint"], FULL_FP)
            self.assertNotIn("proxy", b)  # 该 Profile 无 proxy_dict
            # invite_sync=false → 不调用 invite-sync
            self.assertEqual(state.count("POST", "/admin/accounts/m2a_resync_v2/invite-sync"), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
