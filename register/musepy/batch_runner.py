"""多账号批量注册调度（线程池 + 任务队列 + 独占代理轮换）。

设计参考：
- duwqijlk/muse-protocol：worker 独占 sticky 代理行、max_per_ip 成号计数轮换、
  OTP 发出前的传输失败换代理重试、失败不补号；
- ludwigxs/muse-register：固定大小 ThreadPoolExecutor、任务状态/独立任务日志、
  动态 workers 概念。

入口：
    python example_register.py --count 4 --workers 2 --max-per-ip 6
    python example_register.py --count 4 --workers 2 --proxy-file proxies.txt
"""
from __future__ import annotations

import concurrent.futures as cf
import json
import os
import random
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlsplit

from .proxy_pool import ProxyAllocation, _parse_proxy_parts

_TRANSPORT_MARKERS = (
    "curl: (7)", "curl: (28)", "curl: (35)", "curl: (52)", "curl: (56)",
    "timed out", "timeout", "connectionerror", "connection reset",
    "connection refused", "remotedisconnected", "max retries exceeded",
    "failed to connect", "proxyerror", "tunnel connection failed",
)


def parse_proxy_line(line: str) -> str:
    """host:port:user:pass / host:port / URL → URL；空行和注释返回空串。"""
    text = str(line or "").strip()
    if not text or text.startswith("#"):
        return ""
    if "://" in text:
        return text
    parts = text.split(":")
    if len(parts) == 4:
        host, port, user, password = parts
        return f"http://{user}:{password}@{host}:{port}"
    if len(parts) == 2:
        host, port = parts
        return f"http://{host}:{port}"
    return ""


def load_proxy_lines(proxy_file: str = "", proxy_pool=None) -> list[str]:
    lines: list[str] = []
    if proxy_file:
        try:
            with open(proxy_file, encoding="utf-8") as stream:
                lines = [x.strip() for x in stream if x.strip() and not x.strip().startswith("#")]
        except OSError:
            lines = []
    elif isinstance(proxy_pool, str):
        lines = [x.strip() for x in proxy_pool.replace("\n", ",").split(",") if x.strip()]
    elif isinstance(proxy_pool, (list, tuple)):
        lines = [str(x).strip() for x in proxy_pool if str(x).strip()]
    result: list[str] = []
    for line in lines:
        url = parse_proxy_line(line)
        if url and url not in result:
            result.append(url)
    return result


def allocation_from_url(url: str, country: str = "jp", ttl_minutes: int = 43200) -> ProxyAllocation:
    server, username, password = _parse_proxy_parts(url)
    parsed = urlsplit(url)
    session_id = (parsed.username or "") + "@" + (parsed.hostname or "") if parsed.username else (parsed.hostname or "")
    return ProxyAllocation(
        url=url,
        provider="custom",
        country=(country or "jp").strip().lower(),
        session_id=session_id,
        ttl_minutes=max(1, int(ttl_minutes or 43200)),
        server=server,
        username=username,
        password=password,
    )


def _is_transport_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    text = str(exc).lower()
    return any(marker in text for marker in _TRANSPORT_MARKERS)


def _classify_failure_stage(state: dict | None, err: str = "", transport: bool = False) -> str:
    """把失败归类到 proxy / register / otp / sync / other 之一，供 run_report.json 使用。"""
    if transport:
        return "proxy"
    stage = str((state or {}).get("stage") or "").lower()
    low = str(err or "").lower()
    if stage in ("send_otp", "wait_otp", "otp"):
        return "otp"
    if stage == "sync" or "muse2api" in low or "sync" in low:
        return "sync"
    if stage in ("register", "pre_send", "confirm_otp"):
        return "register"
    if "proxy" in low or "roxy" in low or "sticky" in low:
        return "proxy"
    return "other"


def _copy_state_to_job(job: "JobRecord", state: dict | None) -> None:
    """把 runner 通过 state 回传的账号信息写入 JobRecord（供 run_report.json 使用）。"""
    if not isinstance(state, dict):
        return
    for key in ("profile_id", "email", "muse2api_account_id", "exit_ip"):
        val = state.get(key)
        if val:
            setattr(job, key, str(val))
    sync_ok = state.get("sync_ok")
    if sync_ok is not None:
        job.sync_ok = bool(sync_ok)
    sync_error = state.get("sync_error")
    if sync_error:
        job.sync_error = str(sync_error)[:300]


class ProxyPool:
    """worker 独占代理行；池耗尽时先复用当前行，最后才共享并告警。"""

    def __init__(self, urls: list[str], max_per_ip: int = 6):
        self.urls = list(dict.fromkeys(urls))
        self.max_per_ip = max(1, int(max_per_ip or 6))
        self._lk = threading.Lock()
        self._claims: dict[str, int] = {}
        self._bad: set[str] = set()

    def _add_claim(self, line: str) -> str:
        self._claims[line] = self._claims.get(line, 0) + 1
        return line

    def claim(self, current: str | None = None, avoid: str | None = None) -> str | None:
        with self._lk:
            free = [u for u in self.urls if u not in self._bad and self._claims.get(u, 0) == 0 and u != avoid]
            if free:
                return self._add_claim(random.choice(free))
            if current and current not in self._bad:
                return self._add_claim(current)
            shared = [u for u in self.urls if u not in self._bad and u != avoid]
            if not shared:
                shared = [u for u in self.urls if u not in self._bad]
            if shared:
                line = random.choice(shared)
                print("[batch] 代理池耗尽或全部不可用，共享代理行", flush=True)
                return self._add_claim(line)
        return None

    def release(self, line: str | None) -> None:
        if not line:
            return
        with self._lk:
            count = self._claims.get(line, 0) - 1
            if count > 0:
                self._claims[line] = count
            else:
                self._claims.pop(line, None)

    def mark_bad(self, line: str | None) -> None:
        if not line:
            return
        with self._lk:
            self._bad.add(line)
            self._claims.pop(line, None)


@dataclass
class JobRecord:
    index: int
    status: str = "pending"
    attempts: int = 0
    error: str = ""
    duration: float = 0.0
    log_file: str = ""
    started_at: str = ""
    finished_at: str = ""
    # ---- run_report.json 用的账号维度信息（由 runner 通过 state 回传）----
    profile_id: str = ""
    email: str = ""
    muse2api_account_id: str = ""
    exit_ip: str = ""
    failure_stage: str = ""
    sync_ok: bool | None = None
    sync_error: str = ""


class _JobStdout:
    """按线程分流 stdout：同时写入任务日志和原始终端输出。"""

    def __init__(self, original, echo: bool = True):
        self.original = original
        self.echo = echo
        self.local = threading.local()
        self._lk = threading.Lock()

    def bind(self, file=None):
        self.local.file = file

    def write(self, text):
        fh = getattr(self.local, "file", None)
        if fh is not None:
            try:
                fh.write(text)
            except Exception:
                pass
        if self.echo:
            with self._lk:
                try:
                    self.original.write(text)
                    self.original.flush()
                except Exception:
                    pass
        return len(str(text))

    def flush(self):
        fh = getattr(self.local, "file", None)
        if fh is not None:
            try:
                fh.flush()
            except Exception:
                pass
        if self.echo:
            try:
                self.original.flush()
            except Exception:
                pass

    def __getattr__(self, name):
        return getattr(self.original, name)


def run_batch(
    cfg: dict,
    *,
    count: int = 1,
    workers: int | None = None,
    max_per_ip: int | None = None,
    proxy_file: str | None = None,
    proxy_pool=None,
    runner=None,
    log_dir: str | None = None,
    max_retries: int = 3,
    echo: bool | None = None,
) -> dict:
    """并发运行 count 个注册任务并返回统计。runner 可注入用于离线测试。"""
    count = max(1, int(count or 1))
    cfg = dict(cfg or {})
    workers = int(workers or cfg.get("batch_workers") or 1)
    workers = max(1, min(32, workers))
    strict_proxy = bool(cfg.get("strict_proxy", False))
    explicit_max = int(max_per_ip) if (max_per_ip is not None and int(max_per_ip) > 0) else None
    if explicit_max is not None:
        max_per_ip = explicit_max          # 显式 CLI/参数优先
    elif strict_proxy:
        max_per_ip = 1                     # 严格模式：一号一 IP，不轮换复用
    else:
        max_per_ip = int(cfg.get("batch_max_per_ip") or 6)
    max_retries = max(0, int(max_retries or 0))
    if runner is None:
        import example_register as _example
        runner = _example.main
        if (cfg.get("twofa_test_email") or os.environ.get("TWOFA_TEST_EMAIL")) and (
            cfg.get("twofa_test_password") or os.environ.get("TWOFA_TEST_PASSWORD")
        ):
            raise ValueError("twofa_test 模式是单账号测试，不能用于批量注册；请先清空 twofa_test_email/password")

    pf = proxy_file if proxy_file is not None else str(cfg.get("proxy_file") or "")
    pp = proxy_pool if proxy_pool is not None else cfg.get("proxy_pool")
    proxy_lines = load_proxy_lines(pf, pp)
    pool = ProxyPool(proxy_lines, max_per_ip=max_per_ip) if proxy_lines else None

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    batch_started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    log_dir = log_dir or str(cfg.get("batch_log_dir") or os.path.join("data", "logs", f"batch-{stamp}"))
    os.makedirs(log_dir, exist_ok=True)
    echo = bool(cfg.get("batch_echo", True)) if echo is None else bool(echo)

    jobs = [JobRecord(index=i + 1, log_file=os.path.join(log_dir, f"job-{i + 1:02d}.log")) for i in range(count)]
    job_lock = threading.Lock()
    stats_lock = threading.Lock()
    next_index = [0]
    stats = {
        "total": count, "ok": 0, "failed": 0, "proxy_retries": 0,
        "ip_switches": 0, "workers": workers, "max_per_ip": max_per_ip,
        "proxy_lines": len(proxy_lines), "log_dir": log_dir,
        "strict_proxy": strict_proxy,
    }

    def next_job():
        with job_lock:
            if next_index[0] >= len(jobs):
                return None
            job = jobs[next_index[0]]
            next_index[0] += 1
            return job

    def finish(job: JobRecord, status: str, error: str = "", duration: float = 0.0):
        job.status = status
        job.error = error
        job.duration = round(duration, 3)
        job.finished_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    def worker(wid: int):
        line: str | None = None
        uses = 0
        avoid: str | None = None
        job = next_job()
        while job is not None:
            retries = 0
            while True:
                job.attempts += 1
                job.started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                if pool is not None and line is None:
                    rotated = avoid is not None
                    line = pool.claim(avoid=avoid)
                    if rotated and line is not None:
                        with stats_lock:
                            stats["ip_switches"] += 1
                    avoid = None
                alloc = None
                if line is not None:
                    alloc = allocation_from_url(
                        line,
                        country=str(cfg.get("proxy_country") or "jp"),
                        ttl_minutes=int(cfg.get("proxy_ttl_minutes") or 43200),
                    )
                state: dict = {"stage": "init", "otp_sent": False}
                started = time.time()
                fh = None
                transport = False
                try:
                    fh = open(job.log_file, "a", encoding="utf-8")
                    fh.write(f"\n===== [W{wid}] job {job.index} attempt {job.attempts} =====\n")
                    fh.flush()
                    tee.bind(fh)
                    runner(cfg, proxy_alloc=alloc, state=state)
                    outcome = "ok"
                    err = ""
                except SystemExit as exc:
                    code = exc.code
                    if code in (None, 0):
                        outcome, err = "ok", ""
                    else:
                        outcome, err = "failed", f"SystemExit({code})"
                except Exception as exc:  # noqa: BLE001
                    err = f"{type(exc).__name__}: {exc}"
                    transport = _is_transport_error(exc)
                    if not state.get("otp_sent") and transport and retries < max_retries:
                        outcome = "retry"
                    else:
                        outcome = "transport_error" if transport else "failed"
                finally:
                    tee.bind(None)
                    if fh is not None:
                        try:
                            fh.close()
                        except Exception:
                            pass
                duration = time.time() - started
                masked = alloc.masked_url() if alloc else "-"
                if outcome == "ok":
                    _copy_state_to_job(job, state)
                    # 注册成功但 muse2api 同步失败：账号已注册，失败阶段记为 sync 供报告排查
                    job.failure_stage = "sync" if state.get("sync_ok") is False else ""
                    finish(job, "success", duration=duration)
                    with stats_lock:
                        stats["ok"] += 1
                    print(f"[batch] W{wid} job {job.index}/{count} 成功 ({duration:.1f}s) proxy={masked}", file=sys.__stdout__, flush=True)
                    uses += 1
                    if pool is not None and line and uses >= pool.max_per_ip:
                        pool.release(line)
                        avoid, line, uses = line, None, 0
                    break
                if outcome == "retry":
                    if pool is not None and line:
                        pool.mark_bad(line)
                    line = None
                    retries += 1
                    with stats_lock:
                        stats["proxy_retries"] += 1
                    how = "换代理" if pool is not None else "重建 Roxy/代理会话"
                    print(f"[batch] W{wid} job {job.index} 发送 OTP 前传输失败，{how}重试 #{retries}: {err}", file=sys.__stdout__, flush=True)
                    time.sleep(min(2 * retries, 5))
                    continue
                _copy_state_to_job(job, state)
                job.failure_stage = _classify_failure_stage(state, err, transport)
                finish(job, outcome, err, duration)
                with stats_lock:
                    stats["failed"] += 1
                print(f"[batch] W{wid} job {job.index}/{count} 失败: {err}", file=sys.__stdout__, flush=True)
                break
            job = next_job()
        if pool is not None and line:
            pool.release(line)

    tee = _JobStdout(sys.stdout, echo=echo)
    original_stdout = sys.stdout
    sys.stdout = tee
    try:
        with cf.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="muse-batch") as executor:
            list(executor.map(worker, range(workers)))
    finally:
        sys.stdout = original_stdout

    summary = {
        "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "stats": stats,
        "jobs": [
            {
                "index": j.index, "status": j.status, "attempts": j.attempts,
                "duration": j.duration, "error": j.error, "log_file": j.log_file,
            }
            for j in jobs
        ],
    }
    try:
        with open(os.path.join(log_dir, "summary.json"), "w", encoding="utf-8") as fh:
            json.dump(summary, fh, ensure_ascii=False, indent=2)
    except Exception:
        pass
    stats["jobs"] = summary["jobs"]

    # ---- 结构化运行报告（默认 data/run_reports/run_report.json，可用 run_report_dir 配置）----
    report_dir = str(cfg.get("run_report_dir") or "").strip() or os.path.join("data", "run_reports")
    report_path = ""
    try:
        os.makedirs(report_dir, exist_ok=True)
        report_path = os.path.join(report_dir, "run_report.json")
        report = {
            "started_at": batch_started_at,
            "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "count": count,
            "workers": workers,
            "max_per_ip": max_per_ip,
            "strict_proxy": strict_proxy,
            "proxy_lines": len(proxy_lines),
            "log_dir": log_dir,
            "stats": {
                "total": stats["total"], "ok": stats["ok"], "failed": stats["failed"],
                "proxy_retries": stats["proxy_retries"], "ip_switches": stats["ip_switches"],
            },
            "accounts": [
                {
                    "index": j.index,
                    "status": j.status,
                    "attempts": j.attempts,
                    "failure_stage": j.failure_stage,
                    "profile_id": j.profile_id,
                    "email": j.email,
                    "muse2api_account_id": j.muse2api_account_id,
                    "exit_ip": j.exit_ip,
                    "sync_ok": j.sync_ok,
                    "sync_error": j.sync_error,
                    "error": j.error,
                    "duration": j.duration,
                    "log_file": j.log_file,
                    "started_at": j.started_at,
                    "finished_at": j.finished_at,
                }
                for j in jobs
            ],
        }
        with open(report_path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
    except Exception as e:  # noqa: BLE001
        report_path = ""
        print(f"[batch] 写 run_report.json 失败: {e}", file=sys.__stdout__, flush=True)
    stats["run_report"] = report_path
    return stats
