"""Contract v2: /admin/meta, account extras persisted & listed, legacy imports unchanged.

Offline (no muse.ai, no network): every request goes through the in-process ASGI app and
a throw-away MUSE2API_HOME created by v2_support.
Run: python -m pytest tests/test_contract_v2.py -q   (or: python tests/test_contract_v2.py)
"""
from __future__ import annotations

import hashlib
import json

import pytest

from v2_support import AUTH, app, clean_state, get, post  # noqa: F401


@pytest.fixture(autouse=True)
def _isolated_pool():
    yield from clean_state()


FP = {
    "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "os": "Windows",
    "platform": "Win32",
    "lang": "ja-JP,ja",
    "locale": "ja-JP",
    "timezone": "Asia/Tokyo",
    "viewport": {"width": 1366, "height": 768},
}


def expected_hash(fp: dict) -> str:
    tz = fp.get("tz") or fp.get("timezone") or ""
    parts = [fp.get("ua") or "", fp.get("os") or "", fp.get("lang") or "", tz,
             fp.get("locale") or ""]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def test_admin_meta_reports_contract_v2_and_capabilities(monkeypatch):
    resp = get("/admin/meta")
    assert resp.status_code == 200, resp.body
    data = resp.json()
    assert data["name"] == "muse2api"
    assert data["contract_version"] == 2
    assert isinstance(data["version"], str) and data["version"]
    assert data["capabilities"] == {
        "account_extras": True,
        "idempotent_profile": True,
        "invite_sync": False,
        "leak_check": True,
        "require_proxy": False,
        "fingerprint_emulation": True,
    }
    # require_proxy is reflected live from CFG
    monkeypatch.setattr(app.CFG, "require_proxy", True)
    assert get("/admin/meta").json()["capabilities"]["require_proxy"] is True
    # auth required, and no invite-sync endpoint is advertised or routed
    assert get("/admin/meta", headers={}).status_code == 401
    assert post("/admin/invite-sync", {}).status_code in (404, 405)
    assert get("/admin/invites").status_code == 404


def test_post_account_persists_v2_fields_and_fingerprint_hash():
    payload = {
        "label": "v2-account",
        "cookies": {"hatch_sess": "fixture-sess", "hatch_vml": "fixture-vml"},
        "expires": {"hatch_vml": 2000000000},
        "proxy": {"server": "socks5://127.0.0.1:1080", "username": "fixture-user",
                  "password": "fixture-secret"},
        "contract_version": 2,
        "profile_id": "profile-abc",
        "registered_at": 1900000123,
        "own_invite_code": "INVITE123",
        "invite_max_count": 5,
        "exit_ip": "203.0.113.7",
        "proxy_country": "JP",
        "proxy_session_id": "sess-001",
        "fingerprint": FP,
    }
    resp = post("/admin/accounts", payload)
    assert resp.status_code == 200, resp.body
    body = resp.json()
    assert body["contract_version"] == 2
    assert body["deduped"] is False
    assert body["count"] == 1
    item = body["added"][0]
    for key in ("id", "label", "cookie_count", "expires_at"):
        assert key in item, key
    assert item["label"] == "v2-account"
    assert item["cookie_count"] == 2
    assert item["deduped"] is False
    assert body["isolation"] == {"ok": True, "exit_ip": "203.0.113.7",
                                 "ip_conflict_with": None}

    stored = app.store.get_account(item["id"])
    assert stored is not None
    assert stored["contract_version"] == 2
    assert stored["profile_id"] == "profile-abc"
    assert stored["registered_at"] == 1900000123
    assert stored["own_invite_code"] == "INVITE123"
    assert stored["invite_max_count"] == 5
    assert stored["exit_ip"] == "203.0.113.7"
    assert stored["proxy_country"] == "JP"
    assert stored["proxy_session_id"] == "sess-001"
    assert stored["fingerprint"] == FP
    assert stored["fingerprint_hash"] == expected_hash(FP)
    assert len(stored["fingerprint_hash"]) == 16
    # fresh accounts start in the imported state with a clean ledger
    assert stored["state"] == "imported"
    assert stored["state_reason"] == ""
    assert stored["ip_drift"] is False
    assert stored["consecutive_failures"] == 0
    assert stored["ip_history"] == []
    assert stored["proxy_bound_at"] is not None
    # persisted on disk (atomic JSON store)
    with open(app.CFG.accounts_file, encoding="utf-8") as f:
        disk = {row["id"]: row for row in json.load(f)}
    assert disk[item["id"]]["profile_id"] == "profile-abc"
    assert disk[item["id"]]["fingerprint_hash"] == expected_hash(FP)
    assert disk[item["id"]]["proxy"]["password"] == "fixture-secret"

    # list endpoint exposes the v2 fields but never cookies / proxy password
    listing = get("/admin/accounts")
    assert listing.status_code == 200
    text = listing.body.decode("utf-8")
    assert "fixture-secret" not in text
    assert "fixture-sess" not in text
    assert "fixture-vml" not in text
    entry = next(a for a in listing.json()["accounts"] if a["id"] == item["id"])
    for key in ("state", "state_reason", "exit_ip", "exit_ip_checked_at", "ip_drift",
                "profile_id", "proxy_session_id", "proxy_country", "registered_at",
                "own_invite_code", "invite_max_count", "fingerprint_hash", "ip_history",
                "consecutive_failures", "proxy_bound_at", "contract_version"):
        assert key in entry, key
    assert entry["fingerprint_hash"] == expected_hash(FP)
    assert entry["proxy"] == {"server": "socks5://127.0.0.1:1080",
                              "username": "fixture-user", "has_password": True}
    assert "password" not in entry["proxy"]


def test_post_account_legacy_payload_keeps_old_behavior():
    resp = post("/admin/accounts", {"cookies": {"hatch_sess": "legacy-sess"}})
    assert resp.status_code == 200, resp.body
    body = resp.json()
    assert body["contract_version"] == 2 and body["deduped"] is False and body["count"] == 1
    item = body["added"][0]
    assert {"id", "label", "cookie_count", "expires_at"} <= set(item)
    assert item["cookie_count"] == 1
    assert body["warning"] == ""
    stored = app.store.get_account(item["id"])
    assert stored["contract_version"] == 1
    assert stored["profile_id"] == ""
    assert stored["registered_at"] is None and stored["invite_max_count"] is None
    assert stored["own_invite_code"] == ""
    assert stored["exit_ip"] == ""
    assert stored["fingerprint"] is None and stored["fingerprint_hash"] == ""
    assert stored["state"] == "imported" and stored["ip_drift"] is False


def test_invalid_exit_ip_rejected_and_ipv6_is_canonicalised():
    bad = post("/admin/accounts", {"cookies": {"hatch_sess": "x"},
                                   "exit_ip": "not-an-ip-203.0.113.9"})
    assert bad.status_code == 422
    assert "exit_ip" in bad.body.decode("utf-8")
    assert len(app.store.accounts) == 0
    ok = post("/admin/accounts", {"cookies": {"hatch_sess": "x"},
                                  "exit_ip": "2001:0db8:0000:0000:0000:0000:0000:0001"})
    assert ok.status_code == 200, ok.body
    aid = ok.json()["added"][0]["id"]
    assert app.store.get_account(aid)["exit_ip"] == "2001:db8::1"


def test_invite_max_count_out_of_range_rejected():
    for bad in (-5, 1001):
        resp = post("/admin/accounts", {"cookies": {"hatch_sess": "x"}, "invite_max_count": bad})
        assert resp.status_code == 422, (bad, resp.status_code)
    assert len(app.store.accounts) == 0
    for i, good in enumerate((0, 1000)):
        resp = post("/admin/accounts", {"cookies": {"hatch_sess": f"x{i}"},
                                        "invite_max_count": good})
        assert resp.status_code == 200, (good, resp.body)
        aid = resp.json()["added"][0]["id"]
        assert app.store.get_account(aid)["invite_max_count"] == good
    # omitted stays None for legacy clients
    resp = post("/admin/accounts", {"cookies": {"hatch_sess": "x3"}})
    assert resp.status_code == 200
    assert app.store.get_account(resp.json()["added"][0]["id"])["invite_max_count"] is None


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q", "-p", "no:cacheprovider"]))
