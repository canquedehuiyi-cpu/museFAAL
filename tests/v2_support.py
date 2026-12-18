"""Shared offline harness for contract-v2 / isolation tests (pytest style, no network).

Import this module *before* importing ``app``: it points MUSE2API_HOME / MUSE2API_PROFILE_ROOT
at a throw-away directory under the system temp dir (the repo runners point TMP/TEMP at
D-drive ``.tmp/tmp``) and clears the isolation env vars, so every test talks to its own empty
accounts.json and never touches the real data dir or the C: user profile.
"""
from __future__ import annotations

import asyncio
import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
for _entry in (str(REPO), str(TESTS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

HOME = tempfile.mkdtemp(prefix="muse-v2-")
atexit.register(shutil.rmtree, HOME, True)
os.environ["MUSE2API_KEY"] = "test-only"
os.environ["MUSE2API_HOME"] = HOME
os.environ["MUSE2API_PROFILE_ROOT"] = os.path.join(HOME, "profiles")
for _var in ("MUSE2API_REQUIRE_PROXY", "MUSE2API_PUBLIC_MODE", "MUSE2API_IP_GUARD",
             "MUSE2API_KEEPALIVE_INTERVAL", "MUSE2API_EXIT_IP_URLS", "MUSE2API_IP_CHECK_INTERVAL"):
    os.environ.pop(_var, None)

import app  # noqa: E402
import engine as engine_module  # noqa: E402
import store as store_module  # noqa: E402
from test_async_images import Client  # noqa: E402

AUTH = {"Authorization": "Bearer test-only"}


async def _dispatch(method: str, path: str, payload=None, headers=None):
    async with Client(app.app, AUTH if headers is None else headers) as client:
        return await client.request(method, path, json_data=payload)


def api(method: str, path: str, payload=None, headers=None):
    """Sync ASGI request helper (pytest test functions are sync)."""
    return asyncio.run(_dispatch(method, path, payload, headers))


def post(path, payload=None, headers=None):
    return api("POST", path, payload, headers)


def get(path, headers=None):
    return api("GET", path, None, headers)


def patch(path, payload=None, headers=None):
    return api("PATCH", path, payload, headers)


def delete(path, headers=None):
    return api("DELETE", path, None, headers)


def wipe_accounts():
    for acc in list(app.store.accounts):
        app.store.delete_account(acc["id"])
    app._PROXY_TEST_RECEIPTS.clear()
    app.ACCOUNT_POOL.busy_accounts.clear()
    app.engine._last_http_renew.clear()


def reset_keepalive_globals():
    # asyncio primitives bind to the first loop that waits on them; each pytest test uses its
    # own asyncio.run loop, so hand out fresh ones per test.
    app.KEEPALIVE_WAKE = asyncio.Event()
    app.KEEPALIVE_LOCK = asyncio.Lock()
    app.KEEPALIVE_LOOP = None
    app.KEEPALIVE_STATE.update(running=False, last_run=None, last_result=None, next_run=None,
                               ip_check_last_run=None)
    app.KEEPALIVE_STATE.pop("ip_check_last_result", None)


def clean_state():
    """Generator body for a module-level autouse fixture: empty pool + default flags.

    pytest only auto-applies fixtures declared in the test module (or conftest), so each
    test module declares::

        @pytest.fixture(autouse=True)
        def _isolated_pool():
            yield from clean_state()
    """
    saved = (app.CFG.require_proxy, app.CFG.ip_guard, app.CFG.public_mode,
             app.CFG.keepalive_interval, app.CFG.ip_check_interval, app.CFG.exit_ip_urls)
    app.CFG.require_proxy, app.CFG.ip_guard, app.CFG.public_mode = False, "enforce", False
    wipe_accounts()
    reset_keepalive_globals()
    try:
        yield
    finally:
        wipe_accounts()
        reset_keepalive_globals()
        (app.CFG.require_proxy, app.CFG.ip_guard, app.CFG.public_mode,
         app.CFG.keepalive_interval, app.CFG.ip_check_interval, app.CFG.exit_ip_urls) = saved


def make_proxy(port: int = 18080, username: str = "fixture-user",
               password: str = "fixture-secret", server: str | None = None) -> dict:
    return {"server": server or f"http://127.0.0.1:{port}", "username": username,
            "password": password}


def add_account(payload: dict) -> dict:
    resp = post("/admin/accounts", payload)
    assert resp.status_code == 200, resp.body
    return resp.json()
