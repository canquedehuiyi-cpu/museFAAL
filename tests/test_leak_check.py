"""Leak-check: route + _leak_check_sync structured results, GEN_LOCK/lease cleanup, real
MuseEngine.leak_check with a fake CDP page, and _parse_exit_ip.

Offline: engine.start / engine.leak_check / CDP are fakes; nothing touches Chrome or the network.
Run: python -m pytest tests/test_leak_check.py -q   (or: python tests/test_leak_check.py)
"""
from __future__ import annotations

import itertools
import os
import uuid
from types import SimpleNamespace

import pytest

from v2_support import (HOME, add_account, app, clean_state, engine_module, make_proxy, post)

FP = {"ua": "UA/1", "os": "Windows", "lang": "ja-JP", "tz": "Asia/Tokyo", "locale": "ja-JP"}
_SEQ = itertools.count(1)


@pytest.fixture(autouse=True)
def _isolated_pool():
    yield from clean_state()


def _new_account(exit_ip=None, proxy=True, **extra):
    if exit_ip is None:
        exit_ip = f"203.0.113.{next(_SEQ) % 250 + 1}"
    payload = {"label": "leak-acc", "cookies": {"hatch_sess": "sess-lc"},
               "exit_ip": exit_ip, "fingerprint": FP}
    if proxy:
        payload["proxy"] = make_proxy()
    payload.update(extra)
    body = add_account(payload)
    return body["added"][0]["id"]


def _leak_result(observed="203.0.113.30", candidates=None, host=0, errors=None):
    return {"exit_ip_observed": observed, "webrtc_candidates": list(candidates or []),
            "webrtc_host_candidates": host, "webrtc_host_candidate_list": [],
            "errors": list(errors or [])}


def _fake_engine(monkeypatch, result=None, exc=None):
    calls = {"start": 0, "leak": []}

    def fake_start():
        calls["start"] += 1

    def fake_leak(proxy=None, fingerprint=None, exit_ip_urls=None):
        calls["leak"].append({"proxy": proxy, "fingerprint": fingerprint,
                              "exit_ip_urls": exit_ip_urls})
        if exc is not None:
            raise exc
        return dict(result or {})

    monkeypatch.setattr(app.engine, "start", fake_start)
    monkeypatch.setattr(app.engine, "leak_check", fake_leak)
    return calls


def test_leak_check_clean_pass_updates_ledger(monkeypatch):
    aid = _new_account(exit_ip="203.0.113.30")
    srflx = "candidate:2 1 udp 1686052607 203.0.113.30 60000 typ srflx radix 10.0.0.1"
    calls = _fake_engine(monkeypatch, _leak_result(observed="203.0.113.30", candidates=[srflx]))
    resp = post(f"/admin/accounts/{aid}/leak-check")
    assert resp.status_code == 200, resp.body
    data = resp.json()
    assert data["ok"] is True and data["error"] is None
    assert data["id"] == aid and data["label"] == "leak-acc"
    assert data["exit_ip_expected"] == "203.0.113.30" == data["exit_ip_observed"]
    assert data["webrtc_candidates"] == [srflx]
    assert data["webrtc_host_candidates"] == 0
    assert isinstance(data["checked_at"], int) and data["checked_at"] > 0
    assert calls["start"] == 1 and len(calls["leak"]) == 1
    assert calls["leak"][0]["proxy"] == make_proxy()
    assert calls["leak"][0]["fingerprint"] == FP
    assert calls["leak"][0]["exit_ip_urls"] == list(app.CFG.exit_ip_url_list)
    acc = app.store.get_account(aid)
    assert acc["exit_ip_checked_at"] == data["checked_at"]
    assert acc["exit_ip"] == "203.0.113.30" and acc["state"] == "imported"
    assert acc["state_reason"] == ""
    assert app.GEN_LOCK.locked() is False
    assert aid not in app.ACCOUNT_POOL.busy_accounts


def test_leak_check_binds_missing_exit_ip_and_clears_old_leak_reason(monkeypatch):
    aid = _new_account(exit_ip="")
    app.store.update_account(aid, state_reason="leak-check 未通过: 旧问题")
    _fake_engine(monkeypatch, _leak_result(observed="203.0.113.31"))
    data = post(f"/admin/accounts/{aid}/leak-check").json()
    assert data["ok"] is True
    assert data["exit_ip_expected"] == "203.0.113.31" == data["exit_ip_observed"]
    assert data.get("bound_exit_ip") is True
    acc = app.store.get_account(aid)
    assert acc["exit_ip"] == "203.0.113.31"
    assert acc["state_reason"] == ""
    assert acc["exit_ip_checked_at"] == data["checked_at"]


def test_leak_check_host_candidates_fail_structured(monkeypatch):
    host1 = "candidate:1 1 udp 2122260223 10.0.0.5 50000 typ host"
    host2 = "candidate:3 1 udp 2122260223 192.168.1.9 50001 typ host"
    aid = _new_account(exit_ip="203.0.113.32")
    _fake_engine(monkeypatch, _leak_result(observed="203.0.113.32",
                                           candidates=[host1, host2], host=2))
    resp = post(f"/admin/accounts/{aid}/leak-check")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is False
    assert data["error"].startswith("leak-check 未通过: ")
    assert "WebRTC 暴露 2 个 host 候选" in data["error"]
    assert data["webrtc_host_candidates"] == 2
    acc = app.store.get_account(aid)
    assert acc["state_reason"] == data["error"][:300]
    assert acc["exit_ip_checked_at"] == data["checked_at"]
    assert acc["exit_ip"] == "203.0.113.32"

    # host candidates may come back as a list (counted with len)
    aid2 = _new_account(exit_ip="203.0.113.34")
    _fake_engine(monkeypatch, _leak_result(observed="203.0.113.34",
                                           candidates=[host1, host2], host=[host1, host2]))
    data2 = post(f"/admin/accounts/{aid2}/leak-check").json()
    assert data2["ok"] is False and data2["webrtc_host_candidates"] == 2


def test_leak_check_errors_list_is_truncated(monkeypatch):
    aid = _new_account(exit_ip="203.0.113.30")
    errs = [f"url{i}: failed" for i in range(15)]
    _fake_engine(monkeypatch, _leak_result(observed="203.0.113.30", errors=errs))
    data = post(f"/admin/accounts/{aid}/leak-check").json()
    assert data["ok"] is True
    assert data["errors"] == errs[:10]


def test_leak_check_ip_mismatch_and_unresolved_are_failures(monkeypatch):
    aid = _new_account(exit_ip="203.0.113.33")
    _fake_engine(monkeypatch, _leak_result(observed="198.51.100.9"))
    data = post(f"/admin/accounts/{aid}/leak-check").json()
    assert data["ok"] is False
    assert "出口 IP 不一致" in data["error"]
    assert data["exit_ip_expected"] == "203.0.113.33"
    assert data["exit_ip_observed"] == "198.51.100.9"
    acc = app.store.get_account(aid)
    assert acc["state_reason"] == data["error"][:300]
    assert acc["exit_ip"] == "203.0.113.33"

    # nothing resolved -> failure, nothing bound
    aid2 = _new_account(exit_ip="")
    _fake_engine(monkeypatch, _leak_result(observed=""))
    data2 = post(f"/admin/accounts/{aid2}/leak-check").json()
    assert data2["ok"] is False
    assert "未解析到出口 IP" in data2["error"]
    assert data2["exit_ip_observed"] is None and data2["exit_ip_expected"] is None
    assert app.store.get_account(aid2)["exit_ip"] == ""


def test_leak_check_engine_exceptions_are_structured_never_500(monkeypatch):
    aid = _new_account()
    _fake_engine(monkeypatch, exc=RuntimeError("boom"))
    resp = post(f"/admin/accounts/{aid}/leak-check")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is False and data["error"] == "RuntimeError: boom"
    acc = app.store.get_account(aid)
    assert acc["state"] == "imported" and acc["exit_ip_checked_at"] is None
    assert acc["state_reason"] == ""
    assert app.GEN_LOCK.locked() is False
    assert aid not in app.ACCOUNT_POOL.busy_accounts

    # failure inside engine.start() (browser launch) is also structured
    aid2 = _new_account()
    calls = _fake_engine(monkeypatch, _leak_result())

    def boom_start():
        calls["start"] += 1
        raise RuntimeError("chrome missing")

    monkeypatch.setattr(app.engine, "start", boom_start)
    resp = post(f"/admin/accounts/{aid2}/leak-check")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is False and data["error"] == "RuntimeError: chrome missing"
    assert calls["leak"] == []


def test_leak_check_muse_proxy_error_marks_proxy_error(monkeypatch):
    aid = _new_account()
    _fake_engine(monkeypatch, exc=engine_module.MuseProxyError(
        "proxy_required: 强制代理模式（MUSE2API_REQUIRE_PROXY=1）下拒绝无代理的泄漏检测；未回退直连"))
    resp = post(f"/admin/accounts/{aid}/leak-check")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is False and data["error"].startswith("proxy_required")
    acc = app.store.get_account(aid)
    assert acc["state"] == "proxy_error"
    assert "proxy_required" in acc["state_reason"]
    assert acc["consecutive_failures"] == 1


def test_leak_check_route_guards(monkeypatch):
    assert post("/admin/accounts/nope/leak-check").status_code == 404

    aid = _new_account()
    assert post(f"/admin/accounts/{aid}/leak-check",
                headers={"Authorization": "Bearer wrong"}).status_code == 401

    # account without proxy: 400 at the route, engine never touched
    bare = _new_account(exit_ip="", proxy=False)
    calls = _fake_engine(monkeypatch, _leak_result())
    resp = post(f"/admin/accounts/{bare}/leak-check")
    assert resp.status_code == 400
    assert b"proxy_required" in resp.body
    assert calls["start"] == 0 and calls["leak"] == []

    # direct call (e.g. internal reuse) is structured, never raises
    direct = app._leak_check_sync(bare)
    assert direct["ok"] is False
    assert direct["error"].startswith("proxy_required: 泄漏自检必须经账号代理进行")
    assert direct["exit_ip_expected"] is None
    assert calls["start"] == 0 and calls["leak"] == []

    # busy account -> 409, engine never touched, GEN_LOCK released
    busy = _new_account()
    app.ACCOUNT_POOL.busy_accounts.add(busy)
    try:
        resp = post(f"/admin/accounts/{busy}/leak-check")
    finally:
        app.ACCOUNT_POOL.busy_accounts.discard(busy)
    assert resp.status_code == 409
    assert calls["start"] == 0 and calls["leak"] == []
    assert app.GEN_LOCK.locked() is False


def test_parse_exit_ip_static_cases():
    pe = engine_module.MuseEngine._parse_exit_ip
    assert pe('{"ip":"203.0.113.5"}') == "203.0.113.5"
    assert pe('{"origin":"198.51.100.7, 10.0.0.1"}') == "198.51.100.7"
    assert pe("198.51.100.8\n") == "198.51.100.8"
    assert pe("IPv6 2001:db8::1") == "2001:db8::1"
    assert pe('{"ip":"2001:0db8:0000:0000:0000:0000:0000:0001"}') == "2001:db8::1"
    assert pe('{"ip":"not-an-ip"}') == ""
    assert pe("") == "" and pe(None) == ""
    assert pe("hello world") == ""


class _FakePage:
    def __init__(self, bodies, webrtc):
        self.bodies = list(bodies)
        self.webrtc = list(webrtc)
        self.calls = []
        self.closed = False

    def send(self, method, params=None):
        self.calls.append((method, params))
        return {}

    def js(self, script, **kwargs):
        if kwargs.get("await_promise"):
            self.calls.append(("webrtc", kwargs))
            return list(self.webrtc)
        self.calls.append(("ready", script))
        body = self.bodies.pop(0) if len(self.bodies) > 1 else (
            self.bodies[0] if self.bodies else "")
        return {"ready": "complete", "body": body}

    def close(self):
        self.closed = True


def _engine_with_page(monkeypatch, page):
    base = os.path.join(HOME, "lc-engine-" + uuid.uuid4().hex[:8])
    cfg = SimpleNamespace(profile_dir=os.path.join(base, "profile"),
                          download_dir=os.path.join(base, "downloads"),
                          require_proxy=False, cdp_port=19210)
    eng = engine_module.MuseEngine(cfg)
    eng.browser = None
    eng._open_page = lambda proxy=None, fingerprint=None: page
    return eng


def test_engine_leak_check_with_fake_page_classifies_host_candidates_and_closes_page(monkeypatch):
    host_c = "candidate:1 1 udp 2122260223 10.0.0.5 50000 typ host generation 0"
    srflx_c = "candidate:2 1 udp 1686052607 203.0.113.40 60000 typ srflx radix 10.0.0.5"
    page = _FakePage(['{"ip": "203.0.113.40"}'], [host_c, srflx_c])
    eng = _engine_with_page(monkeypatch, page)
    out = eng.leak_check(proxy=make_proxy(), fingerprint=None,
                         exit_ip_urls=["https://probe.example/ip"])
    assert out["exit_ip_observed"] == "203.0.113.40"
    assert out["webrtc_candidates"] == [host_c, srflx_c]
    assert out["webrtc_host_candidates"] == 1
    assert out["webrtc_host_candidate_list"] == [host_c]
    assert out["errors"] == []
    navs = [p["url"] for m, p in page.calls if m == "Page.navigate"]
    assert navs == ["https://probe.example/ip"]
    # finally: close_current_page() ran even though nothing raised
    assert page.closed is True and eng.page is None


def test_engine_leak_check_falls_back_to_next_exit_ip_url(monkeypatch):
    page = _FakePage(["no ip here", "198.51.100.61"], [])
    eng = _engine_with_page(monkeypatch, page)
    out = eng.leak_check(proxy=None,
                         exit_ip_urls=["https://a.example/ip", "https://b.example/ip"])
    assert out["exit_ip_observed"] == "198.51.100.61"
    assert out["webrtc_candidates"] == [] and out["webrtc_host_candidates"] == 0
    assert len(out["errors"]) == 1 and out["errors"][0].startswith("https://a.example/ip:")
    navs = [p["url"] for m, p in page.calls if m == "Page.navigate"]
    assert navs == ["https://a.example/ip", "https://b.example/ip"]
    assert page.closed is True


def test_engine_leak_check_closes_page_when_open_page_fails(monkeypatch):
    eng = _engine_with_page(monkeypatch, None)

    def boom_open(proxy=None, fingerprint=None):
        raise RuntimeError("no browser")

    eng._open_page = boom_open
    with pytest.raises(RuntimeError, match="no browser"):
        eng.leak_check(proxy=None, exit_ip_urls=["https://probe.example/ip"])
    assert eng.page is None


def test_leak_check_first_bind_respects_ip_guard(monkeypatch):
    holder = _new_account(exit_ip="203.0.113.70")
    binder = _new_account(exit_ip="")
    _fake_engine(monkeypatch, _leak_result(observed="203.0.113.70"))

    # enforce: 409 ip_conflict, no exit_ip binding, GEN_LOCK and lease released
    resp = post(f"/admin/accounts/{binder}/leak-check")
    assert resp.status_code == 409
    assert "ip_conflict" in resp.json()["detail"] and holder in resp.json()["detail"]
    acc = app.store.get_account(binder)
    assert acc["exit_ip"] == "" and acc["exit_ip_checked_at"] is None
    assert acc["state"] == "imported" and acc["state_reason"] == ""
    assert app.GEN_LOCK.locked() is False
    assert binder not in app.ACCOUNT_POOL.busy_accounts

    # warn: binding allowed, result carries warning, one ip_conflict_warn history entry
    monkeypatch.setattr(app.CFG, "ip_guard", "warn")
    resp = post(f"/admin/accounts/{binder}/leak-check")
    assert resp.status_code == 200, resp.body
    data = resp.json()
    assert data["ok"] is True and data["bound_exit_ip"] is True
    assert data["exit_ip_expected"] == "203.0.113.70" == data["exit_ip_observed"]
    assert "ip_conflict" in data["warning"] and data["ip_conflict_with"] == [holder]
    acc = app.store.get_account(binder)
    assert acc["exit_ip"] == "203.0.113.70" and acc["exit_ip_checked_at"] == data["checked_at"]
    warns = [h for h in acc["ip_history"] if h.get("event") == "ip_conflict_warn"]
    assert len(warns) == 1 and warns[0]["conflict_with"] == [holder]

    # different IP: normal bind, no warning, no history noise
    monkeypatch.setattr(app.CFG, "ip_guard", "enforce")
    other = _new_account(exit_ip="")
    _fake_engine(monkeypatch, _leak_result(observed="203.0.113.71"))
    data = post(f"/admin/accounts/{other}/leak-check").json()
    assert data["ok"] is True and data["bound_exit_ip"] is True and "warning" not in data
    acc = app.store.get_account(other)
    assert acc["exit_ip"] == "203.0.113.71" and acc["ip_history"] == []


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q", "-p", "no:cacheprovider"]))
