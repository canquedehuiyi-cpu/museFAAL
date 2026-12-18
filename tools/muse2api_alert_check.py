#!/usr/bin/env python3
"""Read-only alert check for a running muse2api instance (stdlib only).

Environment:
  MUSE2API_URL                 base URL (default http://127.0.0.1:18610)
  MUSE2API_KEY                 admin/API key, sent as ``Authorization: Bearer`` (never printed)
  MUSE2API_KEEPALIVE_INTERVAL  keepalive period in seconds (default 900)
  MUSE2API_HTTP_TIMEOUT        optional request timeout in seconds (default 15)

Reads ``GET /admin/accounts`` (enabled accounts only) and alerts on:
  1. state in expired / proxy_error / ip_drift
  2. last_keepalive older than 2 x interval; an account that has never had a
     successful keepalive (no last_keepalive) is judged by created_at against
     the same 2 x interval window and the alert line names the rule

Output: one human-readable ASCII line per alert (account label / reason are
JSON-escaped so non-ASCII text stays readable without breaking pipes).
Exit codes: 0 = no alerts, 2 = alerts found, 1 = request/parse failure.
Never prints the key, cookies or proxy passwords.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

BAD_STATES = ("expired", "proxy_error", "ip_drift")
DEFAULT_URL = "http://127.0.0.1:18610"
DEFAULT_INTERVAL = 900
DEFAULT_TIMEOUT = 15.0


class FetchError(RuntimeError):
    """Request to /admin/accounts failed or returned an unusable payload (exit code 1)."""


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except Exception:  # noqa: BLE001
            pass


def _q(value: object) -> str:
    """JSON-quote a value so the log line is single-line and ASCII-safe."""
    text = str(value).replace("\r", " ").replace("\n", " ")
    return json.dumps(text, ensure_ascii=True)


def fetch_accounts(url: str, key: str, timeout: float) -> list:
    endpoint = url.rstrip("/") + "/admin/accounts"
    req = urllib.request.Request(endpoint, method="GET", headers={
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            body = resp.read()
    except urllib.error.HTTPError as exc:
        raise FetchError(f"GET /admin/accounts failed: HTTP {exc.code}") from None
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        raise FetchError(f"GET /admin/accounts failed: {type(exc).__name__}: {reason}") from None
    if status != 200:
        raise FetchError(f"GET /admin/accounts failed: HTTP {status}")
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise FetchError("GET /admin/accounts failed: response is not valid JSON") from None
    accounts = data.get("accounts") if isinstance(data, dict) else None
    if not isinstance(accounts, list):
        raise FetchError("GET /admin/accounts failed: unexpected response shape (no accounts list)")
    return accounts


def evaluate(accounts: list, interval: int, now: float) -> list[str]:
    """Return human-readable alert lines for enabled accounts."""
    alerts: list[str] = []
    window = 2 * int(interval)
    for acc in accounts:
        if not isinstance(acc, dict) or not acc.get("enabled", True):
            continue
        aid = str(acc.get("id") or "?")
        label = acc.get("label") or aid
        state = str(acc.get("state") or ("healthy" if acc.get("ok") is True else "imported")).strip().lower()
        if state in BAD_STATES:
            reason = str(acc.get("state_reason") or "")[:160]
            alerts.append(
                f"[state] account={aid} label={_q(label)} state={state} reason={_q(reason)}")
        last_ka = acc.get("last_keepalive")
        created = acc.get("created_at")
        if isinstance(last_ka, (int, float)) and not isinstance(last_ka, bool) and last_ka > 0:
            age = int(now - last_ka)
            if age > window:
                alerts.append(
                    f"[keepalive] account={aid} label={_q(label)} last_keepalive {age}s ago "
                    f"> 2 x interval ({window}s)")
        elif isinstance(created, (int, float)) and not isinstance(created, bool) and created > 0:
            age = int(now - created)
            if age > window:
                alerts.append(
                    f"[keepalive] account={aid} label={_q(label)} no last_keepalive success; "
                    f"created_at {age}s ago > 2 x interval ({window}s) (rule: created_at fallback)")
    return alerts


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(float(str(raw).strip()))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(str(raw).strip())
    except ValueError:
        return default


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    url = os.environ.get("MUSE2API_URL", "").strip() or DEFAULT_URL
    key = os.environ.get("MUSE2API_KEY", "")
    interval = max(1, _env_int("MUSE2API_KEEPALIVE_INTERVAL", DEFAULT_INTERVAL))
    timeout = _env_float("MUSE2API_HTTP_TIMEOUT", DEFAULT_TIMEOUT)
    if timeout <= 0:
        timeout = DEFAULT_TIMEOUT
    if not key:
        print("alert-check failed: MUSE2API_KEY is not set", file=sys.stderr)
        return 1
    try:
        accounts = fetch_accounts(url, key, timeout)
    except FetchError as exc:
        print(f"alert-check failed: {exc}", file=sys.stderr)
        return 1
    now = time.time()
    alerts = evaluate(accounts, interval, now)
    enabled = sum(1 for a in accounts if isinstance(a, dict) and a.get("enabled", True))
    if alerts:
        print(f"ALERT muse2api: {len(alerts)} alert(s) across {enabled} enabled account(s) "
              f"(keepalive interval={interval}s)")
        for line in alerts:
            print(line)
        return 2
    print(f"OK muse2api: {enabled} enabled account(s), no alerts "
          f"(keepalive interval={interval}s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
