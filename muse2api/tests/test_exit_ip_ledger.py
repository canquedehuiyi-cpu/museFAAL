"""Exit-IP ledger: /proxy/check, /ip-audit, ip_history cap and the _fetch_exit_ip probe.

Offline: the exit-IP probe (_fetch_exit_ip) is either monkeypatched or fed a fake requests
Session, so no socket is ever opened.
Run: python -m pytest tests/test_exit_ip_ledger.py -q   (or: python tests/test_exit_ip_ledger.py)
"""
from __future__ import annotations

import copy

import pytest
import requests as requests_module

from v2_support import app, clean_state, get, make_proxy, post


@pytest.fixture(autouse=True)
def _isolated_pool():
    yield from clean_state()


def _boom(*_a, **_k):
    raise AssertionError("_fetch_exit_ip must not be called")


def _make(exit_ip="203.0.113.10", proxy=None, state=None, **extra):
    payload = {"label": "exit-ip-account", "cookies": {"hatch_sess": "s"},
               "proxy": proxy if proxy is not None else make_proxy()}
    if exit_ip:
        payload["exit_ip"] = exit_ip
    payload.update(extra)
    resp = post("/admin/accounts", payload)
    assert resp.status_code == 200, resp.body
    aid = resp.json()["added"][0]["id"]
    if state:
        app.store.update_account(aid, state=state)
    return aid


def test_proxy_check_match_clears_ip_drift_and_records_history(monkeypatch):
    aid = _make(state="ip_drift")
    app.store.update_account(aid, ip_drift=True, state_reason="old drift")
    cookies_before = copy.deepcopy(app.store.get_account(aid)["cookies"])
    last_ka_before = app.store.get_account(aid)["last_keepalive"]
    monkeypatch.setattr(app, "_fetch_exit_ip", lambda proxy=None, urls=None: ("203.0.113.10", ""))
    resp = post(f"/admin/accounts/{aid}/proxy/check")
    assert resp.status_code == 200, resp.body
    data = resp.json()
    assert data["ok"] is True and data["matched"] is True
    assert data["id"] == aid and data["label"] == "exit-ip-account"
    assert data["expected_exit_ip"] == "203.0.113.10"
    assert data["observed_exit_ip"] == "203.0.113.10"
    assert isinstance(data["checked_at"], int)
    assert data["state"] == "healthy" and data["ip_drift"] is False
    acc = app.store.get_account(aid)
    assert acc["state"] == "healthy" and acc["ip_drift"] is False
    assert acc["state_reason"] == ""
    assert acc["exit_ip_checked_at"] == data["checked_at"]
    assert acc["ip_history"][-1] == {"at": data["checked_at"], "expected": "203.0.113.10",
                                     "observed": "203.0.113.10", "matched": True}
    # the check never touches cookies / keepalive / session bookkeeping
    assert acc["cookies"] == cookies_before
    assert acc["last_keepalive"] == last_ka_before
    assert aid not in app.ACCOUNT_POOL.busy_accounts


def test_proxy_check_mismatch_marks_ip_drift(monkeypatch):
    aid = _make(state="healthy")
    monkeypatch.setattr(app, "_fetch_exit_ip", lambda proxy=None, urls=None: ("198.51.100.77", ""))
    resp = post(f"/admin/accounts/{aid}/proxy/check")
    assert resp.status_code == 200, resp.body
    data = resp.json()
    assert data["ok"] is False and data["matched"] is False and data["ip_drift"] is True
    assert data["expected_exit_ip"] == "203.0.113.10"
    assert data["observed_exit_ip"] == "198.51.100.77"
    assert data["state"] == "ip_drift"
    acc = app.store.get_account(aid)
    assert acc["state"] == "ip_drift" and acc["ip_drift"] is True
    assert "203.0.113.10" in acc["state_reason"] and "198.51.100.77" in acc["state_reason"]
    assert acc["exit_ip"] == "203.0.113.10"  # the ledger expectation is not overwritten
    assert acc["ip_history"][-1]["matched"] is False
    assert acc["ip_history"][-1]["expected"] == "203.0.113.10"
    assert acc["ip_history"][-1]["observed"] == "198.51.100.77"
    # drifted accounts are no longer schedulable
    assert app.store.is_schedulable(acc) is False
    assert app.store.pick_account(record_use=False) is None


def test_proxy_check_with_empty_ledger_binds_observed_ip(monkeypatch):
    aid = _make(exit_ip="")
    monkeypatch.setattr(app, "_fetch_exit_ip", lambda proxy=None, urls=None: ("198.51.100.9", ""))
    resp = post(f"/admin/accounts/{aid}/proxy/check")
    data = resp.json()
    assert resp.status_code == 200
    assert data["ok"] is True and data["matched"] is True and data["bound_exit_ip"] is True
    assert data["expected_exit_ip"] is None and data["observed_exit_ip"] == "198.51.100.9"
    acc = app.store.get_account(aid)
    assert acc["exit_ip"] == "198.51.100.9"
    assert acc["ip_drift"] is False
    assert acc["ip_history"][-1] == {"at": data["checked_at"], "expected": None,
                                     "observed": "198.51.100.9", "matched": True}


def test_proxy_check_network_failure_leaves_state_unchanged(monkeypatch):
    aid = _make(state="healthy")
    before = copy.deepcopy(app.store.get_account(aid))
    monkeypatch.setattr(app, "_fetch_exit_ip", lambda proxy=None, urls=None: (None, "ConnectionError"))
    resp = post(f"/admin/accounts/{aid}/proxy/check")
    assert resp.status_code == 200, resp.body
    data = resp.json()
    assert data["ok"] is False and data["matched"] is False
    assert data["observed_exit_ip"] is None
    assert "出口 IP 检测失败" in data["error"] and "ConnectionError" in data["error"]
    assert "账号状态未变更" in data["error"]
    assert data["state"] == "healthy" and data["ip_drift"] is False
    after = app.store.get_account(aid)
    assert after["state"] == before["state"] == "healthy"
    assert after["state_reason"] == before["state_reason"]
    assert after["ip_drift"] == before["ip_drift"] is False
    assert after["exit_ip"] == before["exit_ip"]
    assert after["exit_ip_checked_at"] is None
    assert after["ip_history"] == []


def test_proxy_check_errors_auth_busy_and_missing_proxy(monkeypatch):
    aid = _make()
    assert post(f"/admin/accounts/{aid}/proxy/check", headers={}).status_code == 401
    assert post("/admin/accounts/missing-id/proxy/check").status_code == 404
    app.ACCOUNT_POOL.busy_accounts.add(aid)
    monkeypatch.setattr(app, "_fetch_exit_ip", _boom)
    try:
        resp = post(f"/admin/accounts/{aid}/proxy/check")
        assert resp.status_code == 409
    finally:
        app.ACCOUNT_POOL.busy_accounts.discard(aid)
    bare = app.store.add_account({"hatch_sess": "s"}, "no-proxy")["id"]
    resp = post(f"/admin/accounts/{bare}/proxy/check")
    assert resp.status_code == 400 and "proxy_required" in resp.json()["detail"]


def test_ip_history_keeps_only_the_last_20_entries(monkeypatch):
    aid = _make()
    monkeypatch.setattr(app, "_fetch_exit_ip", lambda proxy=None, urls=None: ("203.0.113.10", ""))
    for _ in range(3):
        assert post(f"/admin/accounts/{aid}/proxy/check").status_code == 200
    assert len(app.store.get_account(aid)["ip_history"]) == 3
    for i in range(25):
        app.store.append_ip_history(aid, {"seq": i})
    hist = app.store.get_account(aid)["ip_history"]
    assert len(hist) == 20
    assert hist[0]["seq"] == 5 and hist[-1]["seq"] == 24


def test_ip_audit_groups_duplicate_ips_sessions_and_missing(monkeypatch):
    monkeypatch.setattr(app.CFG, "ip_guard", "off")
    a1 = _make(exit_ip="203.0.113.1", proxy_session_id="s1")
    a2 = _make(exit_ip="203.0.113.1", proxy_session_id="s2")
    a3 = _make(exit_ip="203.0.113.2", proxy_session_id="s1")
    a4 = _make(exit_ip="")
    a5 = _make(exit_ip="", proxy_session_id="s3")
    assert get("/admin/ip-audit", headers={}).status_code == 401
    resp = get("/admin/ip-audit")
    assert resp.status_code == 200, resp.body
    data = resp.json()
    assert isinstance(data["checked_at"], int)
    assert data["duplicate_ips"] == {"203.0.113.1": [a1, a2]}
    assert data["duplicate_sessions"] == {"s1": [a1, a3]}
    assert data["missing_exit_ip"] == [a4, a5]
    by_id = {row["id"]: row for row in data["accounts"]}
    assert set(by_id) == {a1, a2, a3, a4, a5}
    for row in by_id.values():
        assert {"id", "label", "state", "exit_ip", "exit_ip_checked_at",
                "proxy_session_id", "ip_drift"} <= set(row)
    assert by_id[a1]["exit_ip"] == "203.0.113.1" and by_id[a1]["proxy_session_id"] == "s1"
    assert by_id[a4]["exit_ip"] is None and by_id[a4]["proxy_session_id"] is None
    assert by_id[a4]["ip_drift"] is False and by_id[a4]["state"] == "imported"


class _FakeResponse:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _FakeSession:
    plan: list = []
    calls: list = []
    instances: list = []

    def __init__(self):
        self.trust_env = True
        _FakeSession.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url, timeout=None, allow_redirects=None, **kwargs):
        _FakeSession.calls.append({"url": url, "timeout": timeout,
                                   "allow_redirects": allow_redirects, "kwargs": kwargs})
        item = _FakeSession.plan.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture()
def fake_probe(monkeypatch):
    _FakeSession.plan = []
    _FakeSession.calls = []
    _FakeSession.instances = []
    monkeypatch.setattr(requests_module, "Session", _FakeSession)
    return _FakeSession


def test_fetch_exit_ip_uses_proxy_context_and_parses_json_or_text(fake_probe):
    proxy = make_proxy()
    fake_probe.plan = [_FakeResponse(200, {"ip": "203.0.113.5"})]
    ip, error = app._fetch_exit_ip(proxy, ["https://probe-1.example/ip", "https://probe-2.example/ip"])
    assert (ip, error) == ("203.0.113.5", "")
    call = fake_probe.calls[0]
    assert call["url"] == "https://probe-1.example/ip"
    assert call["timeout"] == (5, 10) and call["allow_redirects"] is False
    assert call["kwargs"]["proxies"] == {
        "http": "http://fixture-user:fixture-secret@127.0.0.1:18080",
        "https": "http://fixture-user:fixture-secret@127.0.0.1:18080"}
    assert fake_probe.instances[0].trust_env is False

    # HTTP error on the first URL falls through to the next URL, plain-text body parses
    fake_probe.plan = [_FakeResponse(503, text="busy"), _FakeResponse(200, text="198.51.100.8\n")]
    ip, error = app._fetch_exit_ip(proxy, ["https://probe-1.example/ip", "https://probe-2.example/ip"])
    assert (ip, error) == ("198.51.100.8", "")
    assert [c["url"] for c in fake_probe.calls[-2:]] == [
        "https://probe-1.example/ip", "https://probe-2.example/ip"]

    # "origin" JSON form (first token wins)
    fake_probe.plan = [_FakeResponse(200, {"origin": "198.51.100.9, 10.0.0.1"})]
    assert app._fetch_exit_ip(proxy, ["https://probe-1.example/ip"]) == ("198.51.100.9", "")

    # all URLs return garbage -> invalid_exit_ip_payload
    fake_probe.plan = [_FakeResponse(200, text="<html>not an ip</html>")]
    assert app._fetch_exit_ip(proxy, ["https://probe-1.example/ip"]) == (None, "invalid_exit_ip_payload")

    # all URLs non-200 -> HTTP <status>
    fake_probe.plan = [_FakeResponse(502, text=""), _FakeResponse(504, text="")]
    assert app._fetch_exit_ip(proxy, ["https://a.example/ip", "https://b.example/ip"]) == (None, "HTTP 504")


def test_fetch_exit_ip_error_summary_never_leaks_credentials(fake_probe):
    proxy = make_proxy()
    secret_exc = RuntimeError("proxy connect failed http://fixture-user:fixture-secret@127.0.0.1:18080")
    fake_probe.plan = [secret_exc]
    result = app._fetch_exit_ip(proxy, ["https://probe-1.example/ip"])
    assert result == (None, "RuntimeError")
    assert "fixture-secret" not in str(result) and "fixture-user" not in str(result)
    # first URL raises, second succeeds
    fake_probe.plan = [secret_exc, _FakeResponse(200, {"ip": "203.0.113.77"})]
    assert app._fetch_exit_ip(proxy, ["https://a.example/ip", "https://b.example/ip"]) == ("203.0.113.77", "")


def test_fetch_exit_ip_defaults_to_cfg_exit_ip_urls(fake_probe, monkeypatch):
    monkeypatch.setattr(app.CFG, "exit_ip_urls", "https://probe-a.example/ip,https://probe-b.example/ip")
    fake_probe.plan = [_FakeResponse(200, {"ip": "203.0.113.8"})]
    assert app._fetch_exit_ip(None) == ("203.0.113.8", "")
    assert fake_probe.calls[0]["url"] == "https://probe-a.example/ip"


def test_proxy_check_first_bind_respects_ip_guard(monkeypatch):
    # A already holds 203.0.113.60; B has an empty ledger and observes the same exit IP
    holder = _make(exit_ip="203.0.113.60", proxy_session_id="sid-holder")
    binder = _make(exit_ip="")
    monkeypatch.setattr(app, "_fetch_exit_ip", lambda proxy=None, urls=None: ("203.0.113.60", ""))

    # enforce: 409 ip_conflict, nothing written (exit_ip / state / history untouched), lease released
    before = copy.deepcopy(app.store.get_account(binder))
    resp = post(f"/admin/accounts/{binder}/proxy/check")
    assert resp.status_code == 409
    assert "ip_conflict" in resp.json()["detail"] and holder in resp.json()["detail"]
    after = app.store.get_account(binder)
    assert after["exit_ip"] == "" and after["state"] == before["state"] == "imported"
    assert after["exit_ip_checked_at"] is None and after["ip_history"] == []
    assert binder not in app.ACCOUNT_POOL.busy_accounts

    # warn: bind allowed, result carries warning, exactly one ip_conflict_warn history entry
    monkeypatch.setattr(app.CFG, "ip_guard", "warn")
    resp = post(f"/admin/accounts/{binder}/proxy/check")
    assert resp.status_code == 200, resp.body
    data = resp.json()
    assert data["ok"] is True and data["matched"] is True and data["bound_exit_ip"] is True
    assert "ip_conflict" in data["warning"] and data["ip_conflict_with"] == [holder]
    after = app.store.get_account(binder)
    assert after["exit_ip"] == "203.0.113.60" and after["ip_drift"] is False
    warns = [h for h in after["ip_history"] if h.get("event") == "ip_conflict_warn"]
    assert len(warns) == 1
    assert warns[0]["conflict_with"] == [holder] and warns[0]["exit_ip"] == "203.0.113.60"
    assert len(after["ip_history"]) == 2  # matched entry + 1 warn entry

    # different IP: normal bind, no warning
    monkeypatch.setattr(app.CFG, "ip_guard", "enforce")
    fresh = _make(exit_ip="")
    monkeypatch.setattr(app, "_fetch_exit_ip", lambda proxy=None, urls=None: ("203.0.113.61", ""))
    resp = post(f"/admin/accounts/{fresh}/proxy/check")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True and data["bound_exit_ip"] is True and "warning" not in data
    assert app.store.get_account(fresh)["exit_ip"] == "203.0.113.61"
    assert app.store.get_account(fresh)["ip_history"][-1]["matched"] is True


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q", "-p", "no:cacheprovider"]))
