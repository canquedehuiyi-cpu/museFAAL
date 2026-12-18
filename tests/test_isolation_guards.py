"""Isolation guards: require_proxy / public_mode / ip_guard and no direct-connection fallback.

Offline: no muse.ai, no real proxy traffic; engines are never started.
Run: python -m pytest tests/test_isolation_guards.py -q   (or: python tests/test_isolation_guards.py)
"""
from __future__ import annotations

import os
import types

import pytest

from v2_support import (HOME, app, clean_state, delete, engine_module, get, make_proxy,
                        patch, post)


@pytest.fixture(autouse=True)
def _isolated_pool():
    yield from clean_state()


def _boom(*_a, **_k):
    raise AssertionError("network / engine path must not be reached")


def test_config_env_defaults_and_parsing(monkeypatch):
    from config import Config
    for var in ("MUSE2API_REQUIRE_PROXY", "MUSE2API_PUBLIC_MODE", "MUSE2API_IP_GUARD",
                "MUSE2API_KEEPALIVE_INTERVAL", "MUSE2API_EXIT_IP_URLS", "MUSE2API_IP_CHECK_INTERVAL"):
        monkeypatch.delenv(var, raising=False)
    base = app.CFG.base_dir
    cfg = Config(base_dir=base)
    assert cfg.require_proxy is False and cfg.public_mode is False
    assert cfg.ip_guard == "enforce"
    assert cfg.keepalive_interval == 900 and cfg.ip_check_interval == 21600
    assert cfg.exit_ip_urls == "https://api.ipify.org?format=json,https://ifconfig.me/ip"
    assert cfg.exit_ip_url_list == ["https://api.ipify.org?format=json", "https://ifconfig.me/ip"]

    monkeypatch.setenv("MUSE2API_REQUIRE_PROXY", "1")
    assert Config(base_dir=base).require_proxy is True
    monkeypatch.setenv("MUSE2API_REQUIRE_PROXY", "true")
    assert Config(base_dir=base).require_proxy is True
    monkeypatch.setenv("MUSE2API_REQUIRE_PROXY", "0")
    assert Config(base_dir=base).require_proxy is False

    # public_mode forces require_proxy even when MUSE2API_REQUIRE_PROXY=0
    monkeypatch.setenv("MUSE2API_PUBLIC_MODE", "1")
    cfg = Config(base_dir=base)
    assert cfg.public_mode is True and cfg.require_proxy is True
    monkeypatch.setenv("MUSE2API_PUBLIC_MODE", "0")

    monkeypatch.setenv("MUSE2API_IP_GUARD", "bogus")
    assert Config(base_dir=base).ip_guard == "enforce"
    monkeypatch.setenv("MUSE2API_IP_GUARD", "WARN")
    assert Config(base_dir=base).ip_guard == "warn"
    monkeypatch.setenv("MUSE2API_IP_GUARD", "off")
    assert Config(base_dir=base).ip_guard == "off"

    monkeypatch.setenv("MUSE2API_KEEPALIVE_INTERVAL", "5")
    assert Config(base_dir=base).keepalive_interval == 30
    monkeypatch.setenv("MUSE2API_KEEPALIVE_INTERVAL", "120")
    assert Config(base_dir=base).keepalive_interval == 120
    monkeypatch.setenv("MUSE2API_IP_CHECK_INTERVAL", "0")
    assert Config(base_dir=base).ip_check_interval == 0
    monkeypatch.setenv("MUSE2API_IP_CHECK_INTERVAL", "-10")
    assert Config(base_dir=base).ip_check_interval == 0

    monkeypatch.setenv("MUSE2API_EXIT_IP_URLS", "https://a.example/ip, ,https://b.example/ip")
    assert Config(base_dir=base).exit_ip_url_list == ["https://a.example/ip", "https://b.example/ip"]


def test_require_proxy_blocks_import_without_proxy(monkeypatch):
    monkeypatch.setattr(app.CFG, "require_proxy", True)
    resp = post("/admin/accounts", {"cookies": {"hatch_sess": "s"}})
    assert resp.status_code == 400
    assert "proxy_required" in resp.json()["detail"]
    assert len(app.store.accounts) == 0
    # with a proxy the import succeeds; a missing exit_ip is allowed with a warning
    resp = post("/admin/accounts", {"cookies": {"hatch_sess": "s"}, "proxy": make_proxy()})
    assert resp.status_code == 200, resp.body
    body = resp.json()
    assert body["count"] == 1
    assert "exit_ip_missing" in body["warning"]
    stored = app.store.get_account(body["added"][0]["id"])
    assert stored["proxy"]["server"] == "http://127.0.0.1:18080"
    assert stored["exit_ip"] == ""


def test_require_proxy_blocks_clearing_proxy_via_patch(monkeypatch):
    created = post("/admin/accounts", {"cookies": {"hatch_sess": "s"},
                                       "proxy": make_proxy()}).json()
    aid = created["added"][0]["id"]
    monkeypatch.setattr(app.CFG, "require_proxy", True)
    resp = patch(f"/admin/accounts/{aid}", {"proxy": None})
    assert resp.status_code == 400
    assert "proxy_required" in resp.json()["detail"]
    assert app.store.get_account(aid)["proxy"]["server"] == "http://127.0.0.1:18080"
    # label-only patch is still allowed
    resp = patch(f"/admin/accounts/{aid}", {"label": "renamed"})
    assert resp.status_code == 200 and resp.json()["label"] == "renamed"
    # replacing the proxy with a new route is allowed; the old proof is cleared for re-test
    resp = patch(f"/admin/accounts/{aid}", {"proxy": make_proxy(port=18100)})
    assert resp.status_code == 200
    after = app.store.get_account(aid)
    assert after["proxy"]["server"] == "http://127.0.0.1:18100"
    assert after["ok"] is None


def test_pick_account_skips_proxy_less_accounts_in_require_proxy_mode(monkeypatch):
    bare = app.store.add_account({"hatch_sess": "s"}, "no-proxy")
    assert app.store.pick_account(record_use=False)["id"] == bare["id"]
    withp = app.store.add_account({"hatch_sess": "s"}, "with-proxy", proxy=make_proxy())
    monkeypatch.setattr(app.CFG, "require_proxy", True)
    assert app.store.is_schedulable(bare) is False
    assert app.store.is_schedulable(withp) is True
    for _ in range(3):
        picked = app.store.pick_account(record_use=False)
        assert picked is not None and picked["id"] == withp["id"]
        assert picked["id"] != bare["id"]
    assert app.store.has_non_cooling_video_account() is True


def test_open_page_without_proxy_raises_muse_proxy_error():
    cfg = types.SimpleNamespace(profile_dir=os.path.join(HOME, "engine-gen"),
                                require_proxy=True, cdp_port=19210, chromium="unused")
    eng = engine_module.MuseEngine(cfg)
    with pytest.raises(engine_module.MuseProxyError) as excinfo:
        eng._open_page(proxy=None)
    assert "proxy_required" in str(excinfo.value)
    assert eng.browser is None  # refused before any browser/context work

    cfg.require_proxy = False
    with pytest.raises(engine_module.MuseGenerationError) as excinfo:
        eng._open_page(proxy=None)
    assert not isinstance(excinfo.value, engine_module.MuseProxyError)


def test_renew_http_and_leak_check_require_proxy_raise_before_any_request(monkeypatch):
    monkeypatch.setattr(engine_module, "request_proxy_context", _boom)
    with pytest.raises(engine_module.MuseProxyError) as e1:
        engine_module.MuseEngine.renew_session_http({"hatch_sess": "s"}, None, require_proxy=True)
    assert "proxy_required" in str(e1.value)
    with pytest.raises(engine_module.MuseProxyError) as e2:
        engine_module.MuseEngine.renew_one_tap_http({"__Host-hatch_one_tap": "t"}, None,
                                                    require_proxy=True)
    assert "proxy_required" in str(e2.value)

    cfg = types.SimpleNamespace(profile_dir=app.CFG.profile_dir, require_proxy=True,
                                cdp_port=19210)
    eng = engine_module.MuseEngine(cfg)
    with pytest.raises(engine_module.MuseProxyError) as e3:
        eng.leak_check(proxy=None)
    assert "proxy_required" in str(e3.value)


def test_leak_check_endpoint_without_proxy_returns_400(monkeypatch):
    aid = app.store.add_account({"hatch_sess": "s"}, "no-proxy")["id"]
    monkeypatch.setattr(app.engine, "start", _boom)
    resp = post(f"/admin/accounts/{aid}/leak-check")
    assert resp.status_code == 400
    assert "proxy_required" in resp.json()["detail"]
    monkeypatch.setattr(app.CFG, "require_proxy", True)
    resp = post(f"/admin/accounts/{aid}/leak-check")
    assert resp.status_code == 400 and "proxy_required" in resp.json()["detail"]
    assert post("/admin/accounts/nope/leak-check").status_code == 404


def test_probe_account_sync_require_proxy_no_proxy_fails_fast(monkeypatch):
    aid = app.store.add_account({"hatch_sess": "s"}, "no-proxy")["id"]
    app.store.update_account(aid, state="healthy", ok=True)
    monkeypatch.setattr(app.CFG, "require_proxy", True)
    monkeypatch.setattr(engine_module, "request_proxy_context", _boom)
    res = app._probe_account_sync(aid, False)
    assert res["ok"] is False
    assert res["error_code"] == "proxy_required"
    assert "proxy_required" in res["error"]
    acc = app.store.get_account(aid)
    assert acc["state"] == "proxy_error"
    assert "proxy_required" in acc["state_reason"]
    assert acc["consecutive_failures"] == 1
    assert acc["ok"] is True  # touch(None) keeps the previous ok flag
    assert aid not in app.ACCOUNT_POOL.busy_accounts


def test_test_account_and_quota_require_proxy_no_proxy_fail_fast(monkeypatch):
    aid = app.store.add_account({"hatch_sess": "s"}, "no-proxy")["id"]
    monkeypatch.setattr(app.CFG, "require_proxy", True)
    monkeypatch.setattr(app.engine, "refresh", _boom)
    monkeypatch.setattr(app.engine, "start", _boom)
    monkeypatch.setattr(app.engine, "quota", _boom)
    resp = post(f"/admin/accounts/{aid}/test")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is False and data["error"] == "proxy_required"
    assert "proxy_required" in data["message"]
    assert "未发起任何 muse.ai 请求" in data["message"]
    assert app.store.get_account(aid)["state"] == "proxy_error"

    resp = post(f"/admin/accounts/{aid}/quota")
    assert resp.status_code == 400 and "proxy_required" in resp.json()["detail"]


def test_ip_guard_enforce_warn_off_and_self_exclusion(monkeypatch):
    first = post("/admin/accounts", {"cookies": {"hatch_sess": "s1"}, "exit_ip": "203.0.113.10",
                                     "proxy_session_id": "sid-a", "profile_id": "p-a"})
    assert first.status_code == 200, first.body
    aid1 = first.json()["added"][0]["id"]

    # enforce (default): same exit_ip -> 409 ip_conflict, nothing added
    resp = post("/admin/accounts", {"cookies": {"hatch_sess": "s2"}, "exit_ip": "203.0.113.10"})
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert "ip_conflict" in detail and "exit_ip" in detail and aid1 in detail
    assert len(app.store.accounts) == 1
    # same proxy_session_id -> 409 ip_conflict
    resp = post("/admin/accounts", {"cookies": {"hatch_sess": "s2"}, "proxy_session_id": "sid-a"})
    assert resp.status_code == 409 and "proxy_session_id" in resp.json()["detail"]
    # different ledger values -> allowed
    ok = post("/admin/accounts", {"cookies": {"hatch_sess": "s3"}, "exit_ip": "203.0.113.11",
                                  "proxy_session_id": "sid-b"})
    assert ok.status_code == 200
    # replay of the same profile with its own ledger values must not conflict with itself
    again = post("/admin/accounts", {"cookies": {"hatch_sess": "s1b"}, "exit_ip": "203.0.113.10",
                                     "proxy_session_id": "sid-a", "profile_id": "p-a"})
    assert again.status_code == 200 and again.json()["deduped"] is True

    # warn: duplicate allowed with ip_conflict warning + ip_history audit entry
    monkeypatch.setattr(app.CFG, "ip_guard", "warn")
    resp = post("/admin/accounts", {"cookies": {"hatch_sess": "s4"}, "exit_ip": "203.0.113.10",
                                    "proxy_session_id": "sid-a"})
    assert resp.status_code == 200, resp.body
    body = resp.json()
    assert "ip_conflict" in body["warning"]
    assert "MUSE2API_IP_GUARD=warn" in body["warning"]
    assert body["isolation"]["ip_conflict_with"] == [aid1]
    aid4 = body["added"][0]["id"]
    hist = app.store.get_account(aid4)["ip_history"]
    assert len(hist) == 1
    assert hist[0]["event"] == "ip_conflict_warn" and hist[0]["conflict_with"] == [aid1]

    # off: no check, no warning, no audit entry
    monkeypatch.setattr(app.CFG, "ip_guard", "off")
    resp = post("/admin/accounts", {"cookies": {"hatch_sess": "s5"}, "exit_ip": "203.0.113.10",
                                    "proxy_session_id": "sid-a"})
    assert resp.status_code == 200, resp.body
    body = resp.json()
    assert "ip_conflict" not in body["warning"]
    aid5 = body["added"][0]["id"]
    assert app.store.get_account(aid5)["ip_history"] == []


def test_ip_guard_conflicts_ignore_disabled_accounts(monkeypatch):
    enabled = post("/admin/accounts", {"cookies": {"hatch_sess": "s1"}, "exit_ip": "203.0.113.50",
                                       "proxy_session_id": "sid-on"}).json()["added"][0]["id"]
    disabled = post("/admin/accounts", {"cookies": {"hatch_sess": "s2"}, "exit_ip": "203.0.113.51",
                                        "proxy_session_id": "sid-off"}).json()["added"][0]["id"]
    resp = patch(f"/admin/accounts/{disabled}", {"enabled": False})
    assert resp.status_code == 200 and resp.json()["state"] == "disabled"

    # a disabled account no longer occupies the ledger: same exit_ip / proxy_session_id imports fine
    ok = post("/admin/accounts", {"cookies": {"hatch_sess": "s3"}, "exit_ip": "203.0.113.51",
                                  "proxy_session_id": "sid-off"})
    assert ok.status_code == 200, ok.body
    assert ok.json()["isolation"]["ip_conflict_with"] is None
    ok_id = ok.json()["added"][0]["id"]

    # enabled accounts still conflict in enforce mode
    for extra in ({"exit_ip": "203.0.113.50"}, {"proxy_session_id": "sid-on"}):
        conflict = post("/admin/accounts", {"cookies": {"hatch_sess": "s4"}, **extra})
        assert conflict.status_code == 409
        assert "ip_conflict" in conflict.json()["detail"]

    # re-enabling the account puts it back on the ledger
    assert delete(f"/admin/accounts/{ok_id}").status_code == 200
    assert patch(f"/admin/accounts/{disabled}", {"enabled": True}).status_code == 200
    again = post("/admin/accounts", {"cookies": {"hatch_sess": "s5"}, "exit_ip": "203.0.113.51",
                                     "proxy_session_id": "sid-off"})
    assert again.status_code == 409 and "ip_conflict" in again.json()["detail"]
    assert disabled in again.json()["detail"]
    assert enabled


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q", "-p", "no:cacheprovider"]))
