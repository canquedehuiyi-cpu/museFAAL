"""Account state machine, keepalive scheduling (busy skip / backoff / wake event) and legacy migration.

Offline: probe / renew functions are monkeypatched; no browser, network or thread pool work
against muse.ai happens.
Run: python -m pytest tests/test_account_state_machine.py -q   (or: python tests/test_account_state_machine.py)
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid

import pytest

from v2_support import (HOME, app, clean_state, engine_module, get, make_proxy, patch, post,
                        reset_keepalive_globals, store_module)
from config import Config  # noqa: E402  (v2_support puts the repo root on sys.path)

Store = store_module.Store


@pytest.fixture(autouse=True)
def _isolated_pool():
    yield from clean_state()


def test_touch_keepalive_transitions():
    aid = app.store.add_account({"hatch_sess": "s", "hatch_vml": "v"}, "sm")["id"]
    acc = lambda: app.store.get_account(aid)  # noqa: E731
    assert acc()["state"] == "imported" and acc()["consecutive_failures"] == 0

    # ok=None from imported -> degraded, failure counted, ok flag untouched
    app.store.touch_keepalive(aid, None, "probe unconfirmed")
    a = acc()
    assert a["state"] == "degraded" and a["ok"] is None
    assert a["consecutive_failures"] == 1
    assert a["state_reason"] == "probe unconfirmed"
    assert a["last_keepalive"] is None
    assert a["note"] == "probe unconfirmed" and a["checked_at"] > 0

    # ok=True -> healthy, failures reset, keepalive stamped, reason cleared
    app.store.touch_keepalive(aid, True, "会话有效")
    a = acc()
    assert a["state"] == "healthy" and a["ok"] is True and a["consecutive_failures"] == 0
    assert a["state_reason"] == "" and a["last_keepalive"] > 0
    assert a["expires_at"] == store_module.account_expiry(
        a["cookies_exp"], a["expiry_anchor"] or a["created_at"])

    # ok=False -> expired
    app.store.touch_keepalive(aid, False, "401 invalid session")
    a = acc()
    assert a["state"] == "expired" and a["ok"] is False and a["consecutive_failures"] == 1
    assert a["state_reason"] == "401 invalid session"

    # ok=None must NOT downgrade expired (still counts the failure)
    app.store.touch_keepalive(aid, None, "network blip")
    a = acc()
    assert a["state"] == "expired" and a["ok"] is False and a["consecutive_failures"] == 2

    # recovery: ok=True from expired -> healthy
    app.store.touch_keepalive(aid, True, "recovered")
    assert acc()["state"] == "healthy" and acc()["consecutive_failures"] == 0

    # ip_drift: ok=True refreshes keepalive but never clears the drift state
    app.store.update_account(aid, ip_drift=True, state="ip_drift")
    app.store.touch_keepalive(aid, True, "still drifted")
    a = acc()
    assert a["state"] == "ip_drift" and a["ip_drift"] is True
    assert a["consecutive_failures"] == 0 and a["last_keepalive"] > 0

    # disabled: ok=True keeps disabled
    app.store.update_account(aid, ip_drift=False, state="disabled", state_reason="管理员禁用")
    before_ka = acc()["last_keepalive"]
    app.store.touch_keepalive(aid, True, "still disabled")
    assert acc()["state"] == "disabled" and acc()["last_keepalive"] >= before_ka

    # disabled is admin intent: mark_state("proxy_error") / touch(False) must not overwrite it (F5)
    app.store.mark_state(aid, "proxy_error", "proxy failed")
    assert acc()["state"] == "disabled" and acc()["state_reason"] == "管理员禁用"
    app.store.touch_keepalive(aid, False, "401 invalid session")
    a = acc()
    assert a["state"] == "disabled" and a["consecutive_failures"] == 1
    assert a["note"] == "401 invalid session"
    app.store.update_account(aid, state="healthy", state_reason="", consecutive_failures=0)

    # proxy_error: ok=None does not downgrade proxy_error, failure counted
    app.store.mark_state(aid, "proxy_error", "proxy failed")
    app.store.update_account(aid, consecutive_failures=0)
    app.store.touch_keepalive(aid, None, "proxy still down")
    a = acc()
    assert a["state"] == "proxy_error" and a["state_reason"] == "proxy failed"
    assert a["consecutive_failures"] == 1


def test_mark_state_records_reason_and_timestamp():
    aid = app.store.add_account({"hatch_sess": "s"}, "ms")["id"]
    t0 = int(time.time())
    out = app.store.mark_state(aid, "proxy_error", "proxy_required: no proxy")
    assert out["state"] == "proxy_error"
    assert out["state_reason"] == "proxy_required: no proxy"
    assert t0 - 2 <= out["state_at"] <= int(time.time()) + 2
    app.store.mark_state(aid, "ip_drift", "x" * 500)
    assert len(app.store.get_account(aid)["state_reason"]) == 300
    assert app.store.mark_state("missing", "disabled", "x") is None


@pytest.mark.parametrize("state", ["disabled", "expired", "proxy_error", "ip_drift"])
def test_pick_account_excludes_unusable_states(state):
    aid = app.store.add_account({"hatch_sess": "s"}, "st")["id"]
    app.store.mark_state(aid, state, "test")
    assert app.store.is_schedulable(app.store.get_account(aid)) is False
    assert app.store.pick_account(record_use=False) is None
    assert app.store.earliest_video_cooldown() is None
    assert app.store.has_non_cooling_video_account() is False


@pytest.mark.parametrize("state", ["imported", "healthy", "degraded"])
def test_pick_account_keeps_usable_states(state):
    aid = app.store.add_account({"hatch_sess": "s"}, "st")["id"]
    app.store.mark_state(aid, state, "test")
    picked = app.store.pick_account(record_use=False)
    assert picked is not None and picked["id"] == aid


def test_pick_account_excludes_ip_drift_flag_and_disabled_accounts():
    aid = app.store.add_account({"hatch_sess": "s"}, "drift")["id"]
    app.store.update_account(aid, ip_drift=True)
    assert app.store.pick_account(record_use=False) is None
    app.store.update_account(aid, ip_drift=False, enabled=False)
    assert app.store.pick_account(record_use=False) is None


def test_legacy_accounts_json_is_backfilled_on_store_init():
    base_dir = os.path.join(HOME, "legacy-store-" + uuid.uuid4().hex[:8])
    os.makedirs(os.path.join(base_dir, "data"), exist_ok=True)
    legacy = [
        {"id": "legacyok0001", "label": "old-ok", "cookies": {"hatch_sess": "s1"},
         "cookies_exp": {}, "expires_at": 1900000000, "enabled": True, "created_at": 1800000000,
         "last_used": None, "last_keepalive": None, "use_count": 3, "ok": True, "note": "old",
         "synced_at": None, "proxy": None},
        {"id": "legacynew002", "label": "old-new", "cookies": {"hatch_sess": "s2"},
         "cookies_exp": {}, "expires_at": 1900000000, "enabled": False, "created_at": 1800000001,
         "last_used": None, "last_keepalive": None, "use_count": 0, "ok": None, "note": "",
         "synced_at": None, "proxy": None},
        {"id": "legacyfp0003", "label": "old-fp", "cookies": {"hatch_sess": "s3"},
         "cookies_exp": {}, "enabled": True, "created_at": 1800000002, "ok": False,
         "state": "not-a-state",
         "fingerprint": {"ua": "LegacyUA", "os": "Linux", "lang": "en-US", "tz": "UTC",
                         "locale": "en-US"}},
    ]
    path = os.path.join(base_dir, "data", "accounts.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(legacy, f)

    cfg = Config(base_dir=base_dir)
    s = Store(cfg)
    by_id = {a["id"]: a for a in s.accounts}
    ok_acc, new_acc, fp_acc = by_id["legacyok0001"], by_id["legacynew002"], by_id["legacyfp0003"]

    for acc in (ok_acc, new_acc, fp_acc):
        assert acc["contract_version"] == 1
        assert acc["profile_id"] == "" and acc["own_invite_code"] == ""
        assert acc["registered_at"] is None and acc["invite_max_count"] is None
        assert acc["exit_ip"] == "" and acc["exit_ip_checked_at"] is None
        assert acc["proxy_country"] == "" and acc["proxy_session_id"] == ""
        assert acc["proxy_bound_at"] is None
        assert acc["ip_history"] == [] and acc["ip_drift"] is False
        assert acc["consecutive_failures"] == 0
        assert acc["state_reason"] == ""
        assert acc["last_renew_type"] == "" and acc["last_renew_at"] is None

    assert ok_acc["state"] == "healthy" and ok_acc["state_at"] == 1800000000
    assert ok_acc["fingerprint"] is None and ok_acc["fingerprint_hash"] == ""
    assert ok_acc["use_count"] == 3 and ok_acc["ok"] is True and ok_acc["note"] == "old"
    assert new_acc["state"] == "imported" and new_acc["enabled"] is False
    assert fp_acc["state"] == "imported"   # invalid legacy state replaced
    assert fp_acc["fingerprint_hash"] == store_module.fingerprint_hash(fp_acc["fingerprint"])
    assert len(fp_acc["fingerprint_hash"]) == 16

    # backfill is persisted so the next init is a no-op
    with open(path, encoding="utf-8") as f:
        on_disk = {row["id"]: row for row in json.load(f)}
    assert on_disk["legacyok0001"]["state"] == "healthy"
    assert on_disk["legacynew002"]["state"] == "imported"
    reloaded = Store(cfg)
    assert [a["state"] for a in reloaded.accounts] == ["healthy", "imported", "imported"]

    # legacy accounts stay schedulable: healthy one is pickable, disabled one never
    assert reloaded.is_schedulable(ok_acc) is True
    assert reloaded.is_schedulable(new_acc) is False
    picked = reloaded.pick_account(record_use=False)
    assert picked is not None and picked["id"] == "legacyok0001"


def test_run_keepalive_all_skips_busy_accounts_and_backs_off_failures(monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(app.CFG, "keepalive_interval", 30)
    busy = app.store.add_account({"hatch_sess": "s"}, "busy")["id"]
    backoff = app.store.add_account({"hatch_sess": "s"}, "backoff")["id"]
    # never kept alive yet (needs_run=True) but the last attempt failed 10s ago -> inside backoff
    app.store.update_account(backoff, consecutive_failures=2, last_keepalive=0,
                             checked_at=now - 10, ok=False)
    due = app.store.add_account({"hatch_sess": "s"}, "due")["id"]

    calls = []

    def fake_probe(aid, check_quota=False):
        calls.append(aid)
        return {"ok": True, "id": aid}

    monkeypatch.setattr(app, "_probe_account_sync", fake_probe)
    app.ACCOUNT_POOL.busy_accounts.add(busy)
    try:
        reset_keepalive_globals()
        summary = asyncio.run(app.run_keepalive_all(force=False))
        assert [r["id"] for r in summary["refreshed"]] == [due]
        assert calls == [due] and summary["refreshed_count"] == 1
        skipped = {row["id"]: row["reason"] for row in summary["skipped"]}
        assert busy in skipped and skipped[busy].startswith("busy")
        assert backoff in skipped and skipped[backoff].startswith("backoff")
        assert summary["skipped_count"] == 2
        assert app.store.get_account(busy)["consecutive_failures"] == 0
        assert app.store.get_account(backoff)["consecutive_failures"] == 2
        assert abs(app.KEEPALIVE_STATE["next_run"] - (now + 30)) <= 5
        assert app.KEEPALIVE_STATE["last_result"]["refreshed_count"] == 1
        assert app.KEEPALIVE_STATE["running"] is False

        # force=True bypasses needs_run and backoff, but never the busy guard
        calls.clear()
        reset_keepalive_globals()
        app.ACCOUNT_POOL.busy_accounts.add(busy)
        summary = asyncio.run(app.run_keepalive_all(force=True))
        assert set(calls) == {backoff, due}
        reasons = {row["id"]: row["reason"] for row in summary["skipped"]}
        assert list(reasons) == [busy] and reasons[busy].startswith("busy")
    finally:
        app.ACCOUNT_POOL.busy_accounts.discard(busy)


def test_probe_account_sync_maps_outcomes_to_states(monkeypatch):
    aid = app.store.add_account({"hatch_sess": "s"}, "probe", proxy=make_proxy())["id"]

    def reset(**kw):
        base = {"state": "healthy", "state_reason": "", "consecutive_failures": 0, "ok": True}
        base.update(kw)
        app.store.update_account(aid, **base)

    def fake_ok(cookies, expires=None, wake_vm=True, proxy=None, require_proxy=False):
        return {"cookies": {"hatch_sess": "s2", "hatch_vml": "v2"},
                "cookies_exp": {"hatch_vml": 2000000000}, "ok": True, "vm_id": "vm-1",
                "vm_state": "RUNNING", "wake_ok": True, "one_tap_renewed": False}

    monkeypatch.setattr(app.engine, "renew_session_http", fake_ok)
    reset()
    res = app._probe_account_sync(aid, False)
    assert res["ok"] is True and res["vm_state"] == "RUNNING"
    acc = app.store.get_account(aid)
    assert acc["state"] == "healthy" and acc["consecutive_failures"] == 0
    assert acc["ok"] is True and acc["last_keepalive"] > 0 and acc["synced_at"] > 0
    assert acc["cookies"] == {"hatch_sess": "s2", "hatch_vml": "v2"}

    def raising(exc):
        def _raise(*_a, **_k):
            raise exc
        return _raise

    # MuseAuthError -> expired + ok False
    reset()
    monkeypatch.setattr(app.engine, "renew_session_http",
                        raising(engine_module.MuseAuthError("401 Invalid session")))
    res = app._probe_account_sync(aid, False)
    assert res["ok"] is False
    acc = app.store.get_account(aid)
    assert acc["state"] == "expired" and acc["ok"] is False
    assert acc["consecutive_failures"] == 1
    assert "保活认证失败" in acc["state_reason"]

    # MuseSessionUnavailable -> degraded, ok kept, rotated cookies merged
    reset()
    monkeypatch.setattr(app.engine, "renew_session_http", raising(
        engine_module.MuseSessionUnavailable("未分配工作区", cookies={"hatch_sess": "rot"},
                                             cookies_exp={}, rotated=True)))
    res = app._probe_account_sync(aid, False)
    assert res["ok"] is False and res["cookies_rotated"] is True
    acc = app.store.get_account(aid)
    assert acc["state"] == "degraded" and acc["ok"] is True
    assert acc["consecutive_failures"] == 1
    assert acc["state_reason"].startswith("保活未确认")
    assert acc["cookies"]["hatch_sess"] == "rot"

    # MuseProxyError -> proxy_error (survives touch(None) downgrade)
    reset()
    monkeypatch.setattr(app.engine, "renew_session_http", raising(
        engine_module.MuseProxyError("proxy_required: 强制代理模式（MUSE2API_REQUIRE_PROXY=1）下拒绝")))
    res = app._probe_account_sync(aid, False)
    assert res["ok"] is False and res["error_code"] == "proxy_required"
    acc = app.store.get_account(aid)
    assert acc["state"] == "proxy_error" and "proxy_required" in acc["state_reason"]
    assert acc["consecutive_failures"] == 1 and acc["ok"] is True

    # generic failure -> degraded, ok kept
    reset()
    monkeypatch.setattr(app.engine, "renew_session_http", raising(RuntimeError("boom")))
    res = app._probe_account_sync(aid, False)
    assert res["ok"] is False
    acc = app.store.get_account(aid)
    assert acc["state"] == "degraded" and acc["ok"] is True
    assert acc["consecutive_failures"] == 1

    # busy lease -> busy:true, nothing touched
    reset()
    app.ACCOUNT_POOL.busy_accounts.add(aid)
    try:
        res = app._probe_account_sync(aid, False)
    finally:
        app.ACCOUNT_POOL.busy_accounts.discard(aid)
    assert res["ok"] is False and res["busy"] is True
    acc = app.store.get_account(aid)
    assert acc["state"] == "healthy" and acc["consecutive_failures"] == 0
    assert acc["state_reason"] == ""


def test_probe_account_sync_records_last_renew_type_and_at(monkeypatch):
    aid = app.store.add_account({"hatch_sess": "s"}, "renew", proxy=make_proxy())["id"]
    assert app.store.get_account(aid)["last_renew_type"] == ""
    assert app.store.get_account(aid)["last_renew_at"] is None

    def fake_renew(one_tap, wake):
        def _fake(cookies, expires=None, wake_vm=True, proxy=None, require_proxy=False):
            return {"cookies": {"hatch_sess": "s2"}, "cookies_exp": {}, "ok": True,
                    "vm_id": "vm-1", "vm_state": "RUNNING", "wake_ok": wake,
                    "one_tap_renewed": one_tap}
        return _fake

    # one_tap wins over wake; wake alone -> vm; neither -> none
    cases = [((True, True), "one_tap"), ((True, False), "one_tap"),
             ((False, True), "vm"), ((False, False), "none")]
    t0 = int(time.time())
    for (one_tap, wake), expected in cases:
        monkeypatch.setattr(app.engine, "renew_session_http", fake_renew(one_tap, wake))
        res = app._probe_account_sync(aid, False)
        assert res["ok"] is True
        acc = app.store.get_account(aid)
        assert acc["last_renew_type"] == expected, (one_tap, wake)
        assert t0 - 2 <= acc["last_renew_at"] <= int(time.time()) + 2
        entry = next(a for a in get("/admin/accounts").json()["accounts"] if a["id"] == aid)
        assert entry["last_renew_type"] == expected
        assert entry["last_renew_at"] == acc["last_renew_at"]

    # a failed probe leaves the last successful renew record untouched
    prev = app.store.get_account(aid)["last_renew_at"]

    def raising(*_a, **_k):
        raise engine_module.MuseAuthError("401 Invalid session")

    monkeypatch.setattr(app.engine, "renew_session_http", raising)
    res = app._probe_account_sync(aid, False)
    assert res["ok"] is False
    acc = app.store.get_account(aid)
    assert acc["last_renew_type"] == "none" and acc["last_renew_at"] == prev


def test_wake_keepalive_sets_event_when_no_loop_is_running():
    reset_keepalive_globals()
    assert not app.KEEPALIVE_WAKE.is_set()
    app._wake_keepalive()
    assert app.KEEPALIVE_WAKE.is_set()


def test_keepalive_loop_wakes_early_on_event(monkeypatch):
    async def scenario():
        reset_keepalive_globals()
        calls = []

        async def fake_run(force=False):
            calls.append(force)
            if len(calls) >= 2:
                raise asyncio.CancelledError
            return {}

        monkeypatch.setattr(app, "run_keepalive_all", fake_run)
        monkeypatch.setattr(app, "_cleanup_storage_sync", lambda: {})
        monkeypatch.setattr(app, "_check_update_sync", lambda *a, **k: {})
        monkeypatch.setattr(app, "_warmup_browser_sync", lambda: None)
        monkeypatch.setattr(app, "_auto_ip_check_due", lambda now_ts=None: False)
        monkeypatch.setattr(app.CFG, "keepalive_interval", 3600)
        monkeypatch.setattr(app.CFG, "ip_check_interval", 0)
        loop = asyncio.get_running_loop()
        task = asyncio.create_task(app._keepalive_loop())
        deadline = loop.time() + 10
        while not calls and loop.time() < deadline:
            await asyncio.sleep(0.05)
        assert calls == [False], "first keepalive round should run after warm-up"
        started = loop.time()
        app._wake_keepalive()
        with pytest.raises(asyncio.CancelledError):
            await task
        elapsed = loop.time() - started
        assert calls == [False, False]
        assert elapsed < 10, f"wake event did not short-circuit the 3600s timeout ({elapsed:.1f}s)"

    try:
        asyncio.run(scenario())
    finally:
        reset_keepalive_globals()


def test_auto_ip_check_due_and_sync(monkeypatch):
    reset_keepalive_globals()
    monkeypatch.setattr(app.CFG, "ip_check_interval", 0)
    assert app._auto_ip_check_due(1_000_000) is False
    monkeypatch.setattr(app.CFG, "ip_check_interval", 60)
    app.KEEPALIVE_STATE["ip_check_last_run"] = None
    assert app._auto_ip_check_due(1_000_000) is False        # first call only initialises
    assert app.KEEPALIVE_STATE["ip_check_last_run"] == 1_000_000
    assert app._auto_ip_check_due(1_000_059) is False
    assert app._auto_ip_check_due(1_000_060) is True

    reset_keepalive_globals()
    disabled = app.store.add_account({"hatch_sess": "s"}, "disabled", proxy=make_proxy())["id"]
    app.store.update_account(disabled, enabled=False)
    bare = app.store.add_account({"hatch_sess": "s"}, "bare")["id"]
    busy = app.store.add_account({"hatch_sess": "s"}, "busy", proxy=make_proxy())["id"]
    drift = app.store.add_account({"hatch_sess": "s"}, "drift", proxy=make_proxy(),
                                  exit_ip="203.0.113.20")["id"]
    good = app.store.add_account({"hatch_sess": "s"}, "good", proxy=make_proxy(),
                                 exit_ip="203.0.113.21")["id"]
    seen = []

    def fake_check(aid):
        seen.append(aid)
        if aid == drift:
            return {"ok": False, "id": aid, "expected_exit_ip": "203.0.113.20",
                    "observed_exit_ip": "198.51.100.44", "matched": False}
        return {"ok": True, "id": aid, "expected_exit_ip": "203.0.113.21",
                "observed_exit_ip": "203.0.113.21", "matched": True}

    monkeypatch.setattr(app, "_exit_ip_check_sync", fake_check)
    app.ACCOUNT_POOL.busy_accounts.add(busy)
    try:
        summary = app._auto_ip_check_sync()
    finally:
        app.ACCOUNT_POOL.busy_accounts.discard(busy)
    assert seen == [drift, good]
    assert summary["skipped_busy"] == [busy]
    assert summary["checked"] == 2 and summary["drifted"] == [drift] and summary["errors"] == 0
    assert app.KEEPALIVE_STATE["ip_check_last_run"] > 0
    assert app.KEEPALIVE_STATE["ip_check_last_result"]["drifted"] == [drift]
    assert bare and disabled  # skipped because no proxy / disabled


def test_run_keepalive_backoff_applies_to_previously_successful_account(monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(app.CFG, "keepalive_interval", 30)
    aid = app.store.add_account({"hatch_sess": "s"}, "was-ok")["id"]
    # 成功过一次（last_keepalive 很旧）之后连续失败，checked_at 随最近一次探测刷新到 10s 前
    app.store.update_account(aid, last_keepalive=now - 7 * 3600, consecutive_failures=1,
                             checked_at=now - 10, ok=False, expires_at=now - 3600,
                             state="expired")
    calls = []

    def fake_probe(a, check_quota=False):
        calls.append(a)
        return {"ok": True, "id": a}

    monkeypatch.setattr(app, "_probe_account_sync", fake_probe)

    async def no_sleep(*_a, **_k):
        return None

    monkeypatch.setattr(app.asyncio, "sleep", no_sleep)
    reset_keepalive_globals()
    summary = asyncio.run(app.run_keepalive_all(force=False))
    assert calls == [] and summary["refreshed_count"] == 0
    skipped = {row["id"]: row["reason"] for row in summary["skipped"]}
    assert skipped[aid].startswith("backoff:") and "连续失败 1 次" in skipped[aid]

    # 退避窗口（30s）过后可再次尝试；旧实现 last_attempt=last_keepalive 会立即重试，永不退避
    app.store.update_account(aid, checked_at=now - 1000)
    reset_keepalive_globals()
    summary = asyncio.run(app.run_keepalive_all(force=False))
    assert calls == [aid] and summary["refreshed_count"] == 1

    # force=True 不受退避影响
    calls.clear()
    app.store.update_account(aid, checked_at=now - 5)
    reset_keepalive_globals()
    summary = asyncio.run(app.run_keepalive_all(force=True))
    assert calls == [aid] and summary["refreshed_count"] == 1


def test_mark_state_validates_and_disabled_survives_failures_until_reenabled(monkeypatch):
    aid = app.store.add_account({"hatch_sess": "s"}, "to-disable", proxy=make_proxy())["id"]
    assert patch(f"/admin/accounts/{aid}", {"enabled": False}).json()["state"] == "disabled"

    # invalid states are rejected loudly and leave the account untouched
    for bogus in ("bogus", "", "DISABLED", "OK", None):
        with pytest.raises(ValueError):
            app.store.mark_state(aid, bogus, "x")
    assert app.store.get_account(aid)["state"] == "disabled"

    # runtime errors never overwrite the admin's disabled state
    app.store.mark_state(aid, "proxy_error", "proxy failed")
    app.store.touch_keepalive(aid, False, "401 invalid session")
    acc = app.store.get_account(aid)
    assert acc["state"] == "disabled" and acc["state_reason"] == "管理员禁用"
    assert acc["consecutive_failures"] == 1 and acc["ok"] is False
    assert acc["note"] == "401 invalid session"

    # no-proxy fail-fast paths (require_proxy) on a disabled account keep it disabled
    bare = app.store.add_account({"hatch_sess": "s"}, "bare-disabled")["id"]
    assert patch(f"/admin/accounts/{bare}", {"enabled": False}).status_code == 200
    monkeypatch.setattr(app.CFG, "require_proxy", True)
    r = post(f"/admin/accounts/{bare}/test")
    assert r.status_code == 200 and r.json()["ok"] is False and r.json()["error"] == "proxy_required"
    r = post(f"/admin/accounts/{bare}/quota")
    assert r.status_code == 400 and "proxy_required" in r.json()["detail"]
    assert app.store.get_account(bare)["state"] == "disabled"

    def raising_proxy(*_a, **_k):
        raise engine_module.MuseProxyError("proxy_required: fixture")

    monkeypatch.setattr(app.engine, "renew_session_http", raising_proxy)
    res = app._probe_account_sync(bare, False)
    assert res["ok"] is False and res.get("error_code") == "proxy_required"
    assert app.store.get_account(bare)["state"] == "disabled"

    # re-enabling via PATCH restores scheduling
    monkeypatch.setattr(app.CFG, "require_proxy", False)
    resp = patch(f"/admin/accounts/{aid}", {"enabled": True})
    assert resp.status_code == 200, resp.body
    acc = app.store.get_account(aid)
    assert acc["state"] in ("imported", "healthy") and acc["state_reason"] == ""
    assert app.store.is_schedulable(acc) is True
    picked = app.store.pick_account(record_use=False)
    assert picked is not None and picked["id"] == aid


def test_ip_drift_state_survives_auth_failure_and_is_cleared_by_proxy_check(monkeypatch):
    aid = app.store.add_account({"hatch_sess": "s"}, "drift", proxy=make_proxy())["id"]
    app.store.update_account(aid, exit_ip="203.0.113.77", state="ip_drift", ip_drift=True,
                             state_reason="出口 IP 漂移：期望 203.0.113.77，实测 198.51.100.9")
    app.store.touch_keepalive(aid, False, "保活认证失败: 401 Invalid session")
    acc = app.store.get_account(aid)
    assert acc["state"] == "ip_drift" and acc["ip_drift"] is True
    assert acc["state_reason"].startswith("出口 IP 漂移")
    assert acc["consecutive_failures"] == 1 and acc["ok"] is False

    # _exit_ip_check_sync still clears the drift because state == "ip_drift"
    monkeypatch.setattr(app, "_fetch_exit_ip", lambda proxy=None, urls=None: ("203.0.113.77", ""))
    res = post(f"/admin/accounts/{aid}/proxy/check").json()
    assert res["ok"] is True and res["matched"] is True
    acc = app.store.get_account(aid)
    assert acc["state"] == "healthy" and acc["ip_drift"] is False and acc["state_reason"] == ""


def test_keepalive_loop_survives_timeout_and_wake_from_thread(monkeypatch):
    async def scenario():
        reset_keepalive_globals()
        calls = []

        async def fake_run(force=False):
            calls.append(force)
            if len(calls) >= 3:
                raise asyncio.CancelledError
            return {}

        monkeypatch.setattr(app, "run_keepalive_all", fake_run)
        monkeypatch.setattr(app, "_cleanup_storage_sync", lambda: {})
        monkeypatch.setattr(app, "_check_update_sync", lambda *a, **k: {})
        monkeypatch.setattr(app, "_warmup_browser_sync", lambda: None)
        monkeypatch.setattr(app, "_auto_ip_check_due", lambda now_ts=None: False)
        monkeypatch.setattr(app.CFG, "keepalive_interval", 3600)
        monkeypatch.setattr(app.CFG, "ip_check_interval", 0)
        real_wait_for = asyncio.wait_for
        wait_timeouts = []

        async def quick_first_wait_for(aw, timeout=None):
            wait_timeouts.append(timeout)
            if len(wait_timeouts) == 1 and timeout and timeout > 0.1:
                timeout = 0.05  # 只把第一轮等待压成 0.05s：模拟 wait_for 超时后循环继续
            return await real_wait_for(aw, timeout=timeout)

        monkeypatch.setattr(app.asyncio, "wait_for", quick_first_wait_for)
        loop = asyncio.get_running_loop()
        task = asyncio.create_task(app._keepalive_loop())
        deadline = loop.time() + 10
        while len(calls) < 1 and loop.time() < deadline:
            await asyncio.sleep(0.01)
        assert app.KEEPALIVE_LOOP is loop
        # 第一轮 wait_for 超时后循环不退出，继续第二轮（等 3600s 之前先等它进入等待）
        while len(calls) < 2 and loop.time() < deadline:
            await asyncio.sleep(0.01)
        assert calls == [False, False], "loop must keep iterating after wait_for timeout"
        await asyncio.sleep(0.05)
        assert len(wait_timeouts) == 2 and wait_timeouts[1] == 3600
        # 从工作线程（POST 路由所在线程）唤醒：call_soon_threadsafe(set) 短路 3600s 等待
        started = loop.time()
        await asyncio.to_thread(app._wake_keepalive)
        with pytest.raises(asyncio.CancelledError):
            await real_wait_for(task, timeout=5)
        elapsed = loop.time() - started
        assert calls == [False, False, False]
        assert elapsed < 2, f"thread-safe wake did not short-circuit the wait ({elapsed:.2f}s)"

    try:
        asyncio.run(scenario())
    finally:
        reset_keepalive_globals()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q", "-p", "no:cacheprovider"]))
