"""Offline tests for tools/muse2api_backup.py and tools/muse2api_alert_check.py.

Backup tests build a throw-away home under the system temp dir (repo runners point
TMP/TEMP at the D-drive .tmp/tmp); alert tests use a local 127.0.0.1 HTTPServer.
Both scripts are executed as subprocesses with the current interpreter.
Run: python -m pytest tests/test_ops_tools.py -q   (or: python tests/test_ops_tools.py)
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
BACKUP = REPO / "tools" / "muse2api_backup.py"
ALERT = REPO / "tools" / "muse2api_alert_check.py"
KEY = "test-secret-key-do-not-print-123"


# --------------------------------------------------------------------------- helpers

def _run(script: Path, args: list[str], env: dict | None = None):
    return subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=60, env=env)


def _clean_env(**extra) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MUSE2API_")}
    env.update(extra)
    return env


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_tool(path: Path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _start_http(status: int = 200, payload=None, body: bytes | None = None):
    seen: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server API
            seen.append({"path": self.path,
                         "authorization": self.headers.get("Authorization")})
            data = body if body is not None else json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}", seen


def _stop_http(srv):
    srv.shutdown()
    srv.server_close()


def _alert_env(url: str, key: str | None = KEY, interval: int = 900) -> dict:
    extra = {"MUSE2API_URL": url, "MUSE2API_KEEPALIVE_INTERVAL": str(interval)}
    if key is not None:
        extra["MUSE2API_KEY"] = key
    return _clean_env(**extra)


def _acc(aid: str, *, state: str = "healthy", last_keepalive=None, created_at=None,
         enabled: bool = True, ok: bool = True, **extra) -> dict:
    now = int(time.time())
    acc = {
        "id": aid, "label": f"label-{aid}", "enabled": enabled, "state": state,
        "state_reason": extra.pop("state_reason", ""),
        "last_keepalive": last_keepalive,
        "created_at": now - 60 if created_at is None else created_at,
        "ok": ok,
        # fixture-only secrets: the script must never echo these
        "cookies": {"hatch_sess": "cookie-secret-value"},
        "proxy": {"server": "http://user:proxy-pass-secret@127.0.0.1:1", "password": "proxy-pass-secret"},
    }
    acc.update(extra)
    return acc


# --------------------------------------------------------------------------- backup

def test_backup_creates_verified_zip_manifest_retention_and_no_secrets(tmp_path):
    home = tmp_path / "home"
    (home / "data").mkdir(parents=True)
    accounts = [{"id": "acc1", "cookies": {"hatch_sess": "secret-sess"}, "state": "healthy"}]
    (home / "data" / "accounts.json").write_text(json.dumps(accounts), encoding="utf-8")
    (home / "data" / "tasks.json").write_text(json.dumps({"task_1": {"status": "done"}}),
                                             encoding="utf-8")
    # files that must NEVER end up in the backup
    (home / ".env").write_text("MUSE2API_KEY=m2a_topsecret\n", encoding="utf-8")
    (home / "data" / "secret.key").write_text("PRIVATE-KEY-MATERIAL\n", encoding="utf-8")

    profiles = tmp_path / "profiles"
    (profiles / "generate" / "Default").mkdir(parents=True)
    (profiles / "generate" / "Default" / "Cookies").write_bytes(b"profile-cookie-bytes")
    (profiles / "generate" / "Local State").write_text('{"os_crypt": {}}', encoding="utf-8")

    out = home / "backups"
    out.mkdir()
    old1 = out / "muse2api-backup-20200101-000000.zip"
    old2 = out / "muse2api-backup-20200102-000000.zip"
    old1.write_bytes(b"old-1")
    old2.write_bytes(b"old-2")

    proc = _run(BACKUP, ["--home", str(home), "--profile-root", str(profiles), "--keep", "2"],
                env=_clean_env())
    assert proc.returncode == 0, proc.stderr
    summary = json.loads(proc.stdout)
    assert set(summary) >= {"path", "bytes", "sha256", "files", "removed"}

    path = Path(summary["path"])
    assert path.is_file()
    assert path.name.startswith("muse2api-backup-") and path.name.endswith(".zip")
    assert summary["bytes"] == path.stat().st_size
    assert summary["sha256"] == _sha256(path)
    assert set(summary["files"]) == {
        "data/accounts.json", "data/tasks.json",
        "profiles/generate/Default/Cookies", "profiles/generate/Local State",
        "manifest.json",
    }

    # retention: only the 20200101 dummy is older than the newest 2 archives
    assert summary["removed"] == [str(old1)]
    assert not old1.exists() and old2.exists() and path.exists()
    assert summary["kept"] == 2

    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        assert "manifest.json" in names and ".env" not in names
        assert not any("secret.key" in n for n in names)
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest["generated_at"].endswith("Z") and manifest["generated_at_unix"] > 0
        assert os.path.normcase(manifest["source"]["home"]) == os.path.normcase(os.path.abspath(home))
        assert os.path.normcase(manifest["source"]["profile_root"]) == os.path.normcase(
            os.path.abspath(profiles))
        by_path = {e["path"]: e for e in manifest["files"]}
        assert set(by_path) == set(summary["files"]) - {"manifest.json"}
        for name, entry in by_path.items():
            data = zf.read(name)
            assert len(data) == entry["size"]
            assert hashlib.sha256(data).hexdigest() == entry["sha256"]
        blob = b"".join(zf.read(n) for n in names)
        assert b"m2a_topsecret" not in blob and b"PRIVATE-KEY-MATERIAL" not in blob

    # verify_backup() accepts the real archive and rejects a tampered copy
    tool = _load_tool(BACKUP)
    assert tool.verify_backup(str(path))["files"] == manifest["files"]
    tampered = path.with_name("tampered.zip")
    with zipfile.ZipFile(path) as src, zipfile.ZipFile(tampered, "w") as dst:
        for info in src.infolist():
            data = src.read(info.filename)
            if info.filename == "data/accounts.json":
                data += b" "
            dst.writestr(info, data)
    with pytest.raises(tool.BackupError, match="accounts.json"):
        tool.verify_backup(str(tampered))

    if os.name == "posix":
        assert (path.stat().st_mode & 0o777) == 0o600


def test_backup_no_targets_and_missing_home_exit_1(tmp_path):
    empty = tmp_path / "empty-home"
    empty.mkdir()
    proc = _run(BACKUP, ["--home", str(empty)], env=_clean_env())
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert "no backup targets" in proc.stderr
    assert not (empty / "backups").exists()

    proc = _run(BACKUP, ["--home", str(tmp_path / "does-not-exist")], env=_clean_env())
    assert proc.returncode == 1
    assert "home directory not found" in proc.stderr


def test_backup_optional_profile_root_collision_and_keep_1(tmp_path):
    home = tmp_path / "home"
    (home / "data").mkdir(parents=True)
    (home / "data" / "accounts.json").write_text("[]", encoding="utf-8")
    args = ["--home", str(home), "--keep", "1",
            "--profile-root", str(tmp_path / "missing-profiles")]
    first = _run(BACKUP, args, env=_clean_env())
    assert first.returncode == 0, first.stderr
    s1 = json.loads(first.stdout)
    assert set(s1["files"]) == {"data/accounts.json", "manifest.json"}
    assert s1["removed"] == []

    # back-to-back run: name collision on the same second must yield a fresh archive,
    # and --keep 1 removes the previous one (never the new one)
    second = _run(BACKUP, args, env=_clean_env())
    assert second.returncode == 0, second.stderr
    s2 = json.loads(second.stdout)
    assert s2["path"] != s1["path"]
    assert s2["removed"] == [s1["path"]]
    assert Path(s2["path"]).exists() and not Path(s1["path"]).exists()
    assert s2["kept"] == 1


# --------------------------------------------------------------------------- alert check

def test_alert_check_ok_returns_0_and_sends_bearer(tmp_path):
    now = int(time.time())
    payload = {"accounts": [
        _acc("ok-1", last_keepalive=now - 60, created_at=now - 100000),
        _acc("never-ka-but-new", last_keepalive=None, created_at=now - 100),
        _acc("disabled-expired", state="expired", enabled=False, last_keepalive=now - 60),
        {"id": "legacy-ok", "label": "legacy", "enabled": True, "ok": True,
         "last_keepalive": now - 60},  # no state field -> healthy by ok=True
    ]}
    srv, url, seen = _start_http(200, payload)
    try:
        proc = _run(ALERT, [], env=_alert_env(url))
    finally:
        _stop_http(srv)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.startswith("OK muse2api: 3 enabled account(s), no alerts")
    assert "ALERT" not in proc.stdout
    assert seen == [{"path": "/admin/accounts", "authorization": f"Bearer {KEY}"}]
    combined = proc.stdout + proc.stderr
    for secret in (KEY, "cookie-secret-value", "proxy-pass-secret"):
        assert secret not in combined


def test_alert_check_state_alerts_return_2_and_ignore_disabled():
    now = int(time.time())
    payload = {"accounts": [
        _acc("st-expired", state="expired", state_reason="401 Invalid session",
             last_keepalive=now - 10),
        _acc("st-proxy", state="proxy_error", state_reason="proxy 407", last_keepalive=now - 10),
        _acc("st-drift", state="ip_drift", state_reason="出口 IP 漂移", last_keepalive=now - 10),
        _acc("st-healthy", state="healthy", last_keepalive=now - 10),
        _acc("st-disabled", state="expired", enabled=False, last_keepalive=now - 10),
    ]}
    srv, url, _seen = _start_http(200, payload)
    try:
        proc = _run(ALERT, [], env=_alert_env(url))
    finally:
        _stop_http(srv)
    assert proc.returncode == 2, proc.stderr
    lines = proc.stdout.splitlines()
    assert lines[0].startswith("ALERT muse2api: 3 alert(s) across 4 enabled account(s)")
    alert_lines = [ln for ln in lines[1:] if ln.strip()]
    assert len(alert_lines) == 3
    assert all(ln.startswith("[state] ") for ln in alert_lines)
    text = proc.stdout
    for aid in ("st-expired", "st-proxy", "st-drift"):
        assert aid in text
    assert "st-healthy" not in text and "st-disabled" not in text
    assert "state=expired" in text and "state=proxy_error" in text and "state=ip_drift" in text
    assert "401 Invalid session" in text
    assert "[keepalive]" not in text
    for secret in (KEY, "cookie-secret-value", "proxy-pass-secret"):
        assert secret not in proc.stdout + proc.stderr


def test_alert_check_stale_keepalive_rules_return_2():
    now = int(time.time())
    payload = {"accounts": [
        # interval 900 -> window 1800s
        _acc("ka-stale", last_keepalive=now - 2000, created_at=now - 10),
        _acc("ka-fresh", last_keepalive=now - 1000, created_at=now - 10),
        _acc("ka-never-old", last_keepalive=None, created_at=now - 2000),
        _acc("ka-zero-old", last_keepalive=0, created_at=now - 2000),
        _acc("ka-never-new", last_keepalive=None, created_at=now - 100),
    ]}
    srv, url, _seen = _start_http(200, payload)
    try:
        proc = _run(ALERT, [], env=_alert_env(url, interval=900))
    finally:
        _stop_http(srv)
    assert proc.returncode == 2, proc.stderr
    lines = proc.stdout.splitlines()
    assert lines[0].startswith("ALERT muse2api: 3 alert(s) across 5 enabled account(s)")
    ka_lines = [ln for ln in lines[1:] if ln.startswith("[keepalive] ")]
    assert len(ka_lines) == 3
    assert "[state]" not in proc.stdout
    text = proc.stdout
    assert "ka-stale" in text and "> 2 x interval (1800s)" in text
    assert "last_keepalive" in next(ln for ln in ka_lines if "ka-stale" in ln)
    for never in ("ka-never-old", "ka-zero-old"):
        line = next(ln for ln in ka_lines if never in ln)
        assert "no last_keepalive success" in line and "created_at" in line
        assert "(rule: created_at fallback)" in line
    assert "ka-fresh" not in text and "ka-never-new" not in text
    assert KEY not in proc.stdout + proc.stderr


@pytest.mark.parametrize("status,body,marker", [
    (401, None, "HTTP 401"),
    (500, None, "HTTP 500"),
    (200, b"{not-json", "not valid JSON"),
    (200, json.dumps({"accounts": "nope"}).encode(), "unexpected response shape"),
])
def test_alert_check_request_and_parse_failures_return_1(status, body, marker):
    srv, url, _seen = _start_http(status, {"detail": "nope"}, body)
    try:
        proc = _run(ALERT, [], env=_alert_env(url))
    finally:
        _stop_http(srv)
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert marker in proc.stderr
    assert KEY not in proc.stdout + proc.stderr


def test_alert_check_connection_failure_and_missing_key_return_1():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    dead_port = sock.getsockname()[1]
    sock.close()

    proc = _run(ALERT, [], env=_alert_env(f"http://127.0.0.1:{dead_port}"))
    assert proc.returncode == 1
    assert "GET /admin/accounts failed" in proc.stderr
    assert KEY not in proc.stdout + proc.stderr

    proc = _run(ALERT, [], env=_alert_env("http://127.0.0.1:1", key=None))
    assert proc.returncode == 1
    assert "MUSE2API_KEY is not set" in proc.stderr


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q", "-p", "no:cacheprovider"]))
