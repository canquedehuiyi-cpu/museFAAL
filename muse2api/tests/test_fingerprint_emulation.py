"""Fingerprint emulation: build_emulation_commands pure cases + _open_page wiring.

Offline: CDP / browser are fakes; nothing connects to Chromium or muse.ai.
Run: python -m pytest tests/test_fingerprint_emulation.py -q   (or: python tests/test_fingerprint_emulation.py)
"""
from __future__ import annotations

import inspect
import os
import uuid
from types import SimpleNamespace

import pytest

from v2_support import HOME, app, clean_state, engine_module

FP = {
    "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "os": "Windows",
    "lang": "ja-JP,ja;q=0.9",
    "tz": "Asia/Tokyo",
    "locale": "ja-JP",
    "viewport": {"width": 1366, "height": 768},
}
DEFAULT_METRICS = {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False}


@pytest.fixture(autouse=True)
def _isolated_pool():
    yield from clean_state()


def _metrics(width, height, **extra):
    out = {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False}
    out.update(extra)
    return ("Emulation.setDeviceMetricsOverride", out)


def test_build_emulation_commands_full_fingerprint_order_and_params():
    cmds = engine_module.build_emulation_commands(FP)
    assert cmds == [
        ("Emulation.setUserAgentOverride", {"userAgent": FP["ua"],
                                            "acceptLanguage": "ja-JP,ja;q=0.9",
                                            "platform": "Windows"}),
        ("Emulation.setTimezoneOverride", {"timezoneId": "Asia/Tokyo"}),
        ("Emulation.setLocaleOverride", {"locale": "ja-JP"}),
        _metrics(1366, 768),
    ]
    assert [name for name, _ in cmds] == [
        "Emulation.setUserAgentOverride", "Emulation.setTimezoneOverride",
        "Emulation.setLocaleOverride", "Emulation.setDeviceMetricsOverride"]


def test_build_emulation_commands_empty_inputs_return_no_commands():
    for empty in (None, {}, [], "fp", 0):
        assert engine_module.build_emulation_commands(empty) == []


def test_build_emulation_commands_skips_blank_fields_and_falls_back():
    cmds = engine_module.build_emulation_commands(
        {"ua": "   ", "lang": "", "tz": "   ", "locale": " ", "viewport": "wide"})
    assert cmds == [_metrics(1440, 900)]
    # only UA -> UA override carries just userAgent, nothing else is emitted
    cmds = engine_module.build_emulation_commands({"ua": "UA/1"})
    assert cmds == [("Emulation.setUserAgentOverride", {"userAgent": "UA/1"}),
                    _metrics(1440, 900)]
    # platform wins over os; timezone wins over tz
    cmds = engine_module.build_emulation_commands(
        {"platform": "Win32", "os": "Windows", "timezone": "Europe/Berlin", "tz": "UTC"})
    assert cmds == [
        ("Emulation.setUserAgentOverride", {"platform": "Win32"}),
        ("Emulation.setTimezoneOverride", {"timezoneId": "Europe/Berlin"}),
        _metrics(1440, 900),
    ]
    # os is used when platform is absent
    assert engine_module.build_emulation_commands({"os": "Linux"})[0] == (
        "Emulation.setUserAgentOverride", {"platform": "Linux"})


def test_build_emulation_commands_clamps_and_parses_viewport():
    def metrics(**viewport):
        cmds = engine_module.build_emulation_commands({"viewport": viewport})
        assert len(cmds) == 1 and cmds[0][0] == "Emulation.setDeviceMetricsOverride"
        return cmds[0][1]

    assert metrics(width=100, height=50)["width"] == 320
    assert metrics(width=100, height=50)["height"] == 240
    assert metrics(width=99999, height=99999)["width"] == 4096
    assert metrics(width=99999, height=99999)["height"] == 4096
    assert metrics(width="1280", height="720")["width"] == 1280
    assert metrics(width="1280", height="720")["height"] == 720
    assert metrics(width="bogus", height=None)["width"] == 1440
    assert metrics(width="bogus", height=None)["height"] == 900
    assert metrics(width=-5)["width"] == 320
    assert metrics() == DEFAULT_METRICS


def test_engine_start_hardens_webrtc_and_quic():
    src = inspect.getsource(engine_module.MuseEngine.start)
    assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" in src
    assert "--disable-quic" in src


class FakeBrowser:
    def __init__(self):
        self.sent = []

    def send(self, method, params=None):
        self.sent.append((method, params))
        if method == "Target.createBrowserContext":
            return {"result": {"browserContextId": "ctx-1"}}
        if method == "Target.createTarget":
            return {"result": {"targetId": "t-1"}}
        return {}


class FakePage:
    instances = []
    fail_methods = set()

    def __init__(self, url, timeout=180):
        self.url, self.timeout = url, timeout
        self.sent = []
        self.closed = False
        FakePage.instances.append(self)

    def send(self, method, params=None):
        self.sent.append((method, params))
        if method in FakePage.fail_methods:
            raise RuntimeError(f"emulation {method} failed")
        return {}

    def close(self):
        self.closed = True

    def js(self, *args, **kwargs):
        return None


def _engine(require_proxy=False):
    base = os.path.join(HOME, "fp-engine-" + uuid.uuid4().hex[:8])
    cfg = SimpleNamespace(profile_dir=os.path.join(base, "profile"),
                          download_dir=os.path.join(base, "downloads"),
                          require_proxy=require_proxy, cdp_port=19210)
    eng = engine_module.MuseEngine(cfg)
    eng.browser = FakeBrowser()
    return eng


def test_open_page_sends_emulation_commands_after_page_setup(monkeypatch):
    FakePage.instances, FakePage.fail_methods = [], set()
    monkeypatch.setattr(engine_module, "CDP", FakePage)
    eng = _engine()
    page = eng._open_page(proxy=None, fingerprint=FP)
    assert page.url == "ws://127.0.0.1:19210/devtools/page/t-1"
    methods = [m for m, _ in page.sent]
    assert methods[:4] == ["Network.enable", "Page.enable", "Runtime.enable",
                           "Browser.setDownloadBehavior"]
    emu = [(m, p) for m, p in page.sent if m.startswith("Emulation.")]
    assert emu == engine_module.build_emulation_commands(FP)
    assert eng.current_context_id == "ctx-1"
    eng.page = page
    eng._close_page()
    assert page.closed is True


def test_open_page_logs_and_continues_when_one_emulation_command_fails(monkeypatch):
    FakePage.instances, FakePage.fail_methods = [], {"Emulation.setTimezoneOverride"}
    monkeypatch.setattr(engine_module, "CDP", FakePage)
    eng = _engine()
    page = eng._open_page(proxy=None, fingerprint=FP)
    assert page is not None
    methods = [m for m, _ in page.sent]
    # failed command is still attempted, later commands still run, page is returned
    assert methods.index("Emulation.setTimezoneOverride") < methods.index("Emulation.setLocaleOverride")
    assert methods[-1] == "Emulation.setDeviceMetricsOverride"
    eng.page = page
    eng._close_page()


def test_open_page_uses_thread_local_fingerprint_snapshot(monkeypatch):
    FakePage.instances, FakePage.fail_methods = [], set()
    monkeypatch.setattr(engine_module, "CDP", FakePage)
    monkeypatch.setattr(app.engine, "browser", FakeBrowser())

    def emu_of(page):
        return [(m, p) for m, p in page.sent if m.startswith("Emulation.")]

    app._bind_account_proxy({"proxy": None, "fingerprint": FP})
    try:
        page = app.engine._open_page(proxy=None)
        assert emu_of(page) == engine_module.build_emulation_commands(FP)
        # explicit fingerprint argument wins over the snapshot
        page_explicit = app.engine._open_page(
            proxy=None, fingerprint={"locale": "de-DE", "viewport": {"width": 1024, "height": 768}})
        assert emu_of(page_explicit) == engine_module.build_emulation_commands(
            {"locale": "de-DE", "viewport": {"width": 1024, "height": 768}})
    finally:
        app._clear_account_proxy()
        app.engine.page = page
        app.engine._close_page()

    # snapshot cleared: no fingerprint -> no emulation commands at all
    page2 = app.engine._open_page(proxy=None)
    try:
        assert emu_of(page2) == []
    finally:
        app.engine.page = page2
        app.engine._close_page()


def test_open_page_without_fingerprint_skips_emulation(monkeypatch):
    FakePage.instances, FakePage.fail_methods = [], set()
    monkeypatch.setattr(engine_module, "CDP", FakePage)
    eng = _engine()
    page = eng._open_page(proxy=None)
    assert [m for m, _ in page.sent if m.startswith("Emulation.")] == []
    eng.page = page
    eng._close_page()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q", "-p", "no:cacheprovider"]))
