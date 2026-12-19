"""Contract v2 idempotent import: profile_id replay updates credentials, preserves runtime state.

Offline; uses the throw-away MUSE2API_HOME from v2_support.
Run: python -m pytest tests/test_idempotent_import.py -q   (or: python tests/test_idempotent_import.py)
"""
from __future__ import annotations

import copy
import hashlib
import time

import pytest

from v2_support import (app, clean_state, engine_module, make_proxy, post, store_module)  # noqa: F401

VML_TTL = store_module.VML_TTL
fingerprint_hash = store_module.fingerprint_hash

FP1 = {"ua": "Mozilla/5.0 FixtureA", "os": "Windows", "lang": "en-US",
       "tz": "America/New_York", "locale": "en-US"}
FP2 = {"ua": "Mozilla/5.0 FixtureB", "os": "Linux", "lang": "de-DE",
       "timezone": "Europe/Berlin", "locale": "de-DE"}


@pytest.fixture(autouse=True)
def _isolated_pool():
    yield from clean_state()


def _create(**overrides):
    payload = {
        "label": "first",
        "cookies": {"hatch_sess": "sess-v1", "hatch_vml": "vml-v1"},
        "proxy": make_proxy(port=18080),
        "contract_version": 2,
        "profile_id": "prof-001",
        "registered_at": 1900000123,
        "own_invite_code": "INVITE1",
        "invite_max_count": 5,
        "exit_ip": "203.0.113.10",
        "proxy_country": "JP",
        "proxy_session_id": "sid-1",
        "fingerprint": FP1,
    }
    payload.update(overrides)
    resp = post("/admin/accounts", payload)
    assert resp.status_code == 200, resp.body
    return resp.json()


def _simulate_runtime(aid):
    app.store.update_account(
        aid, last_keepalive=1900000100, use_count=7,
        quota={"found": True, "plan": "Free plan"}, state="healthy", state_reason="",
        ok=True, note="runtime", synced_at=1900000050, checked_at=1900000051,
        last_used=1900000052, proxy_status={"ok": True, "exit_ip": "203.0.113.10"},
        video_timestamps=[1900000100])


def test_replay_same_profile_id_refreshes_cookies_and_preserves_runtime_state():
    created = _create()
    aid = created["added"][0]["id"]
    assert created["deduped"] is False and created["added"][0]["deduped"] is False
    _simulate_runtime(aid)

    # Replay from the registration worker: same profile, same proxy, new cookies, more ledger fields.
    payload = {
        "label": "first-renamed",
        "cookies": {"hatch_sess": "sess-v2", "hatch_vml": "vml-v2"},
        "proxy": make_proxy(port=18080),
        "contract_version": 2,
        "profile_id": "prof-001",
        "registered_at": 1900000999,
        "own_invite_code": "INVITE2",
        "invite_max_count": 9,
        "exit_ip": "203.0.113.10",           # same IP: must not conflict with itself
        "proxy_country": "US",
        "proxy_session_id": "sid-2",
        "fingerprint": FP2,
    }
    before_replay = int(time.time())
    resp = post("/admin/accounts", payload)
    assert resp.status_code == 200, resp.body
    body = resp.json()
    assert body["contract_version"] == 2
    assert body["deduped"] is True
    assert body["count"] == 1
    item = body["added"][0]
    assert item["id"] == aid
    assert item["deduped"] is True
    assert item["label"] == "first-renamed"
    assert item["cookie_count"] == 2
    assert body["isolation"]["ip_conflict_with"] is None
    assert len(app.store.accounts) == 1

    after = app.store.get_account(aid)
    # credentials + expiry recalculated from the new cookie
    assert after["cookies"] == {"hatch_sess": "sess-v2", "hatch_vml": "vml-v2"}
    assert after["cookies_exp"] == {}
    assert before_replay - 3 <= after["expiry_anchor"] <= int(time.time()) + 3
    assert abs(after["expires_at"] - (after["expiry_anchor"] + VML_TTL)) <= 2
    # ledger / extras refreshed
    assert after["registered_at"] == 1900000999
    assert after["own_invite_code"] == "INVITE2" and after["invite_max_count"] == 9
    assert after["exit_ip"] == "203.0.113.10"
    assert after["proxy_country"] == "US" and after["proxy_session_id"] == "sid-2"
    assert after["fingerprint"] == FP2
    assert after["fingerprint_hash"] == fingerprint_hash(FP2)
    # runtime state preserved exactly
    assert after["last_keepalive"] == 1900000100
    assert after["use_count"] == 7
    assert after["quota"] == {"found": True, "plan": "Free plan"}
    assert after["state"] == "healthy" and after["state_reason"] == ""
    assert after["ok"] is True and after["note"] == "runtime"
    assert after["synced_at"] == 1900000050 and after["checked_at"] == 1900000051
    assert after["last_used"] == 1900000052
    assert after["video_timestamps"] == [1900000100]
    assert after["proxy_status"] == {"ok": True, "exit_ip": "203.0.113.10"}
    assert after["proxy"]["server"] == "http://127.0.0.1:18080"


def test_replay_with_expires_recalc_and_optional_fields_kept_when_omitted():
    created = _create()
    aid = created["added"][0]["id"]
    _simulate_runtime(aid)
    # Replay with a real hatch_vml expiry and no label/fingerprint/ledger fields.
    resp = post("/admin/accounts", {
        "cookies": {"hatch_sess": "sess-v3", "hatch_vml": "vml-v3"},
        "expires": {"hatch_vml": 2100000000},
        "profile_id": "prof-001",
    })
    assert resp.status_code == 200, resp.body
    body = resp.json()
    assert body["deduped"] is True and body["added"][0]["id"] == aid
    after = app.store.get_account(aid)
    assert after["cookies"]["hatch_sess"] == "sess-v3"
    assert after["cookies_exp"] == {"hatch_vml": 2100000000}
    assert after["expires_at"] == 2100000000
    assert after["expiry_anchor"] is None
    # omitted fields do not erase previously recorded values
    assert after["label"] == "first"
    assert after["fingerprint"] == FP1 and after["fingerprint_hash"] == fingerprint_hash(FP1)
    assert after["own_invite_code"] == "INVITE1" and after["invite_max_count"] == 5
    assert after["exit_ip"] == "203.0.113.10" and after["proxy_session_id"] == "sid-1"
    assert after["proxy_country"] == "JP"
    # runtime preserved
    assert after["last_keepalive"] == 1900000100 and after["use_count"] == 7
    assert after["state"] == "healthy" and after["quota"] == {"found": True, "plan": "Free plan"}


def test_replay_with_changed_proxy_updates_proxy_but_keeps_runtime_state():
    created = _create()
    aid = created["added"][0]["id"]
    _simulate_runtime(aid)
    resp = post("/admin/accounts", {
        "cookies": {"hatch_sess": "sess-v2", "hatch_vml": "vml-v2"},
        "profile_id": "prof-001",
        "proxy": make_proxy(port=18099),
        "proxy_session_id": "sid-2",
    })
    assert resp.status_code == 200, resp.body
    assert resp.json()["deduped"] is True
    after = app.store.get_account(aid)
    assert after["proxy"]["server"] == "http://127.0.0.1:18099"
    assert after["proxy"]["password"] == "fixture-secret"
    # proof tied to the old proxy route is dropped; keepalive/quota/state stay (re-checked next keepalive)
    assert after["proxy_status"] == {}
    assert after["last_keepalive"] == 1900000100
    assert after["state"] == "healthy" and after["ok"] is True
    assert after["use_count"] == 7 and after["quota"] == {"found": True, "plan": "Free plan"}
    assert after["proxy_bound_at"] >= after["created_at"]


def test_replay_on_busy_account_returns_409_and_changes_nothing():
    created = _create(profile_id="prof-busy")
    aid = created["added"][0]["id"]
    before = copy.deepcopy(app.store.get_account(aid))
    app.ACCOUNT_POOL.busy_accounts.add(aid)
    try:
        resp = post("/admin/accounts", {
            "label": "should-not-apply",
            "cookies": {"hatch_sess": "sess-new", "hatch_vml": "vml-new"},
            "profile_id": "prof-busy",
            "exit_ip": "198.51.100.1",
        })
    finally:
        app.ACCOUNT_POOL.busy_accounts.discard(aid)
    assert resp.status_code == 409
    assert len(app.store.accounts) == 1
    after = app.store.get_account(aid)
    assert after["cookies"] == before["cookies"]
    assert after["label"] == before["label"]
    assert after["exit_ip"] == before["exit_ip"]
    assert after["ip_history"] == before["ip_history"]


def test_empty_profile_id_never_dedupes():
    for i in range(3):
        payload = {"cookies": {"hatch_sess": "same-cookie"}}
        if i == 1:
            payload["profile_id"] = ""
        if i == 2:
            payload["profile_id"] = "   "   # stripped to empty -> not an identity
        resp = post("/admin/accounts", payload)
        assert resp.status_code == 200, resp.body
        body = resp.json()
        assert body["deduped"] is False and body["added"][0]["deduped"] is False
    ids = [a["id"] for a in app.store.accounts]
    assert len(ids) == 3 and len(set(ids)) == 3


def test_replay_fingerprint_hash_variants():
    created = _create(profile_id="prof-fp")
    aid = created["added"][0]["id"]
    assert app.store.get_account(aid)["fingerprint_hash"] == fingerprint_hash(FP1)
    # replay without fingerprint: old fingerprint + hash stay
    resp = post("/admin/accounts", {"cookies": {"hatch_sess": "s"}, "profile_id": "prof-fp"})
    assert resp.status_code == 200 and resp.json()["deduped"] is True
    assert app.store.get_account(aid)["fingerprint"] == FP1
    assert app.store.get_account(aid)["fingerprint_hash"] == fingerprint_hash(FP1)
    # replay with a different fingerprint: both replaced, hash matches the canonical tz key
    resp = post("/admin/accounts", {"cookies": {"hatch_sess": "s"}, "profile_id": "prof-fp",
                                    "fingerprint": FP2})
    assert resp.status_code == 200
    stored = app.store.get_account(aid)
    assert stored["fingerprint"] == FP2
    assert stored["fingerprint_hash"] == fingerprint_hash(FP2)
    assert stored["fingerprint_hash"] != fingerprint_hash(FP1)
    expected = hashlib.sha256(
        "|".join([FP2["ua"], FP2["os"], FP2["lang"], FP2["timezone"], FP2["locale"]]).encode()
    ).hexdigest()[:16]
    assert stored["fingerprint_hash"] == expected and len(expected) == 16
    # pure helper edge cases
    assert fingerprint_hash(None) == ""
    assert fingerprint_hash({"ua": " ", "os": "", "lang": "", "tz": "", "locale": ""}) == ""
    assert fingerprint_hash({"tz": "UTC"}) == hashlib.sha256(b"|||UTC|").hexdigest()[:16]


def test_replay_conflict_409_leaves_runtime_caches_and_receipt_untouched():
    created = _create(profile_id="prof-409")
    aid = created["added"][0]["id"]
    other = _create(profile_id="prof-other", exit_ip="198.51.100.20",
                    proxy=make_proxy(port=18082), proxy_session_id="sid-other")
    assert other["added"][0]["id"] != aid

    receipt = {"identity": "fixture", "at": 1.0, "result": {"ok": True}}
    app.engine._last_http_renew[aid] = 1234567890
    app._PROXY_TEST_RECEIPTS[aid] = dict(receipt)
    before = copy.deepcopy(app.store.get_account(aid))

    # replay: changed proxy + exit_ip collides with the other account -> 409 before any side effect
    resp = post("/admin/accounts", {
        "label": "should-not-apply", "cookies": {"hatch_sess": "sess-x"},
        "profile_id": "prof-409", "proxy": make_proxy(port=18099),
        "exit_ip": "198.51.100.20",
    })
    assert resp.status_code == 409 and "ip_conflict" in resp.json()["detail"]
    assert app.engine._last_http_renew.get(aid) == 1234567890
    assert app._PROXY_TEST_RECEIPTS.get(aid) == receipt
    assert app.store.get_account(aid) == before

    # replay with unchanged proxy does not clear the proxy test receipt either
    resp = post("/admin/accounts", {"cookies": {"hatch_sess": "sess-y"},
                                    "profile_id": "prof-409", "proxy": make_proxy(port=18080)})
    assert resp.status_code == 200, resp.body
    assert app._PROXY_TEST_RECEIPTS.get(aid) == receipt
    assert app.engine._last_http_renew.get(aid) == 1234567890

    # a real proxy change still drops both caches
    resp = post("/admin/accounts", {"cookies": {"hatch_sess": "sess-z"},
                                    "profile_id": "prof-409", "proxy": make_proxy(port=18099)})
    assert resp.status_code == 200, resp.body
    assert aid not in app._PROXY_TEST_RECEIPTS
    assert aid not in app.engine._last_http_renew


def test_fingerprint_hash_prefers_timezone_over_tz():
    fp = {"ua": "UA/1", "os": "Linux", "lang": "en-US", "tz": "UTC",
          "timezone": "Asia/Tokyo", "locale": "en-US"}
    expected = hashlib.sha256("UA/1|Linux|en-US|Asia/Tokyo|en-US".encode()).hexdigest()[:16]
    assert fingerprint_hash(fp) == expected
    # same precedence as engine.build_emulation_commands
    cmds = engine_module.build_emulation_commands(fp)
    assert ("Emulation.setTimezoneOverride", {"timezoneId": "Asia/Tokyo"}) in cmds
    # fallback to tz when timezone is absent/blank; client payloads only send timezone
    assert fingerprint_hash({"tz": "UTC"}) == hashlib.sha256(b"|||UTC|").hexdigest()[:16]
    assert fingerprint_hash({"tz": "UTC", "timezone": "  "}) == fingerprint_hash({"tz": "UTC"})
    assert fingerprint_hash({"timezone": "Asia/Tokyo"}) == hashlib.sha256(b"|||Asia/Tokyo|").hexdigest()[:16]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q", "-p", "no:cacheprovider"]))
