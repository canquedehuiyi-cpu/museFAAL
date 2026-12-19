"""账号池与任务存储（JSON 落盘，原子写）。"""
from __future__ import annotations

import copy
import hashlib
import ipaddress
import json
import os
import tempfile
import threading
import time
import uuid

from proxy import public_proxy

_LOCK = threading.RLock()

# 登录会话存在性检查；可用性仍须经上游认证（与 engine 一致）
# hatch_vml 是可选工作区令牌，缺失不能据此拒绝会话导入
ESSENTIAL_COOKIES = ("hatch_sess",)
ONE_TAP_COOKIE = "__Host-hatch_one_tap"
DEVICE_COOKIE = "hatch_native_auth_device"

# 登录态瞬时握手 cookie（仅在 /api/auth/native/* 10 分钟窗口内使用，落盘保存会残留负有效期垃圾）
EPHEMERAL_AUTH_COOKIES = frozenset({
    "hatch_native_auth_csrf",
    "hatch_native_auth_state",
    "hatch_native_auth_temp",
    "hatch_native_auth_save_login",
    "hatch_native_auth_provider_sso",
    "hatch_native_auth_provider_disclosure",
    "hatch_native_auth_provider_completion",
    "oauth_csrf_token",
    "hatch_post_login_oauth_url",
})

# One-Tap 静默免密续签提前量：
#   - hatch_sess 寿命 30 天（/api/session 仅续签 48h hatch_vml，不延长 hatch_sess），剩 <15 天提前续签
#   - hatch_native_auth_device 寿命 30 天，剩 <15 天提前续签
#   - __Host-hatch_one_tap 寿命 90 天，剩 <30 天提前续签
SESS_RENEW_THRESHOLD = 15 * 86400
DEVICE_RENEW_THRESHOLD = 15 * 86400
ONETAP_RENEW_THRESHOLD = 30 * 86400


def _is_pos(v) -> bool:
    try:
        return int(v) > 0
    except (TypeError, ValueError):
        return False


def clean_auth_cookies(cookies: dict | None,
                       cookies_exp: dict | None = None) -> tuple[dict, dict]:
    """清理瞬时认证握手 cookie 与无效过期时间戳，保留有效业务及免密续签凭据。"""
    ck = {k: v for k, v in (cookies or {}).items()
          if v and k not in EPHEMERAL_AUTH_COOKIES}
    ce = {k: int(v) for k, v in (cookies_exp or {}).items()
          if _is_pos(v) and k not in EPHEMERAL_AUTH_COOKIES}
    return ck, ce


def needs_one_tap_renewal(cookies: dict | None,
                          cookies_exp: dict | None = None,
                          now: float | None = None) -> bool:
    """判断账号是否具备 __Host-hatch_one_tap 且已进入静默免密续签窗口。"""
    ck = cookies or {}
    if not ck.get(ONE_TAP_COOKIE):
        return False
    ce = cookies_exp or {}
    now_ts = int(time.time() if now is None else now)
    ot_exp = ce.get(ONE_TAP_COOKIE)
    if _is_pos(ot_exp) and int(ot_exp) <= now_ts:
        return False
    if not ck.get("hatch_sess"):
        return True
    sess_exp = ce.get("hatch_sess")
    if _is_pos(sess_exp) and (int(sess_exp) - now_ts) < SESS_RENEW_THRESHOLD:
        return True
    dev_exp = ce.get(DEVICE_COOKIE)
    if ck.get(DEVICE_COOKIE) and _is_pos(dev_exp) and (int(dev_exp) - now_ts) < DEVICE_RENEW_THRESHOLD:
        return True
    if _is_pos(ot_exp) and (int(ot_exp) - now_ts) < ONETAP_RENEW_THRESHOLD:
        return True
    return False


# hatch_vml 固定约 2 天（由 /api/session 续签），hatch_sess 固定 30 天（由 One-Tap 免密续签）。
# 账号实际可用截止时间取决于两者中较早到期的一条，避免 hatch_sess 临期时仍虚报「剩 48 小时」。
VML_TTL = 2 * 86400


def min_expiry(cookies_exp: dict | None) -> int | None:
    """核心 cookie 里最早过期的那个（通用兜底，不区分哪条决定寿命）。"""
    if not cookies_exp:
        return None
    vals = []
    for name in ESSENTIAL_COOKIES:
        v = cookies_exp.get(name)
        try:
            v = int(v)
        except (TypeError, ValueError):
            continue
        if v > 0:
            vals.append(v)
    if not vals:
        for v in cookies_exp.values():
            try:
                v = int(v)
            except (TypeError, ValueError):
                continue
            if v > 0:
                vals.append(v)
    return min(vals) if vals else None


def account_expiry(cookies_exp: dict | None,
                   base_ts: int | None = None) -> int | None:
    """账号实际失效时间。

    优先级：
      1) hatch_vml 的真实 expires（最准）；
      2) 拿不到就用 base_ts(导入/同步时刻) + VML_TTL 估算 —— 因为寿命就是 2 天；
      3) 都没有再退回核心 cookie 最早过期。
    """
    ce = cookies_exp or {}
    vml = ce.get("hatch_vml")
    sess = ce.get("hatch_sess")
    if _is_pos(vml):
        exp = int(vml)
    elif base_ts:
        exp = int(base_ts) + VML_TTL
    else:
        exp = min_expiry(ce)
    if _is_pos(sess):
        sess_ts = int(sess)
        exp = min(exp, sess_ts) if exp is not None else sess_ts
    return exp


# ---------- 接入契约 v2：账号状态机、出口 IP 台账、指纹哈希 ----------

# 账号状态：
#   imported   刚导入，尚未验证
#   healthy    会话正常，可调度
#   degraded   检测未确认（网络/上游异常），可调度但优先度低
#   expired    认证过期（401 等），不调度
#   proxy_error 代理异常/强制代理模式下缺代理，不调度
#   ip_drift   出口 IP 漂移，不调度
#   disabled   管理员禁用，不调度（除非开启 keepalive_disabled_accounts 仅保活）
VALID_STATES = ("imported", "healthy", "degraded", "expired", "proxy_error", "ip_drift", "disabled")
UNUSABLE_STATES = ("disabled", "expired", "ip_drift", "proxy_error")
IP_HISTORY_LIMIT = 20


def normalize_exit_ip(value) -> str:
    """规范出口 IP：合法 IP 返回标准文本；空值/非法值返回空串。"""
    s = str(value or "").strip()
    if not s:
        return ""
    try:
        return str(ipaddress.ip_address(s))
    except ValueError:
        return ""


def fingerprint_hash(fp: dict | None) -> str:
    """sha256(规范化 ua|os|lang|tz|locale) 前 16 位十六进制；无指纹返回空串。"""
    if not isinstance(fp, dict):
        return ""
    # 与 engine.build_emulation_commands 的优先级保持一致：timezone 优先于 tz（先 strip 再取舍）。
    tz = str(fp.get("timezone") or "").strip() or str(fp.get("tz") or "").strip()
    parts = [str(fp.get("ua") or "").strip(),
             str(fp.get("os") or "").strip(),
             str(fp.get("lang") or "").strip(),
             str(tz).strip(),
             str(fp.get("locale") or "").strip()]
    if not any(parts):
        return ""
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def _backfill_account(acc: dict, now: int | None = None) -> bool:
    """为旧版 accounts.json 补契约 v2 字段默认值；返回是否发生变更。"""
    ts = int(now if now is not None else time.time())
    changed = False
    defaults = {
        "contract_version": 1,
        "profile_id": "",
        "registered_at": None,
        "own_invite_code": "",
        "invite_max_count": None,
        "exit_ip": "",
        "exit_ip_checked_at": None,
        "proxy_country": "",
        "proxy_session_id": "",
        "proxy_bound_at": None,
        "ip_history": [],
        "ip_drift": False,
        "state": "healthy" if acc.get("ok") is True else "imported",
        "state_reason": "",
        "state_at": acc.get("created_at") or ts,
        "consecutive_failures": 0,
        "fingerprint": None,
        "fingerprint_hash": "",
        "last_renew_type": "",
        "last_renew_at": None,
    }
    for k, v in defaults.items():
        if k not in acc:
            acc[k] = copy.deepcopy(v)
            changed = True
    if acc.get("fingerprint_hash") in (None, "") and acc.get("fingerprint"):
        acc["fingerprint_hash"] = fingerprint_hash(acc.get("fingerprint"))
        changed = True
    if acc.get("state") not in VALID_STATES:
        acc["state"] = "healthy" if acc.get("ok") is True else "imported"
        changed = True
    if not isinstance(acc.get("ip_history"), list):
        acc["ip_history"] = []
        changed = True
    return changed


def _read(path: str, default):
    if not os.path.isfile(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def _write(path: str, obj):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class Store:
    def __init__(self, cfg):
        self.cfg = cfg
        self._last_task_disk_write = 0.0
        self.accounts: list[dict] = _read(cfg.accounts_file, [])
        migrated = False
        now = int(time.time())
        for a in self.accounts:
            ck, ce = clean_auth_cookies(a.get("cookies"), a.get("cookies_exp"))
            a["cookies"] = ck
            a["cookies_exp"] = ce
            if _is_pos(ce.get("hatch_vml")) or _is_pos(ce.get("hatch_sess")):
                a["expires_at"] = account_expiry(
                    ce, a.get("expiry_anchor") or a.get("created_at"))
            if _backfill_account(a, now):
                migrated = True
        if migrated:
            _write(cfg.accounts_file, self.accounts)
        self.tasks: dict[str, dict] = _read(cfg.tasks_file, {})
        self.seed_video_history_from_tasks()

    # ---------- 账号 ----------
    def add_account(self, cookies: dict, label: str = "",
                    cookies_exp: dict | None = None,
                    proxy: dict | None = None,
                    contract_version: int | None = 1,
                    profile_id: str = "",
                    registered_at: int | None = None,
                    own_invite_code: str = "",
                    invite_max_count: int | None = None,
                    exit_ip: str = "",
                    exit_ip_checked_at: int | None = None,
                    proxy_country: str = "",
                    proxy_session_id: str = "",
                    proxy_bound_at: int | None = None,
                    ip_history: list | None = None,
                    ip_drift: bool = False,
                    state: str | None = None,
                    state_reason: str = "",
                    consecutive_failures: int = 0,
                    fingerprint: dict | None = None,
                    last_renew_type: str = "",
                    last_renew_at: int | None = None) -> dict:
        """新增账号（旧调用 add_account(cookies, label) 行为不变）；支持契约 v2 字段与出口 IP 台账。"""
        with _LOCK:
            aid = uuid.uuid4().hex[:12]
            ck, exp = clean_auth_cookies(cookies, cookies_exp)
            now = int(time.time())
            fp = copy.deepcopy(fingerprint) if isinstance(fingerprint, dict) else None
            acc = {"id": aid, "label": label or aid, "cookies": ck,
                   "cookies_exp": exp, "expires_at": account_expiry(exp, now),
                   "expiry_anchor": None,
                   "enabled": True, "created_at": now,
                   "last_used": None, "last_keepalive": None, "use_count": 0,
                   "ok": None, "note": "", "synced_at": None,
                   "proxy": copy.deepcopy(proxy) if proxy else None,
                   # ---- 接入契约 v2 ----
                   "contract_version": int(contract_version) if contract_version is not None else 1,
                   "profile_id": (profile_id or "").strip(),
                   "registered_at": registered_at,
                   "own_invite_code": (own_invite_code or "").strip(),
                   "invite_max_count": invite_max_count,
                   # ---- 出口 IP 台账 ----
                   "exit_ip": normalize_exit_ip(exit_ip),
                   "exit_ip_checked_at": exit_ip_checked_at,
                   "proxy_country": (proxy_country or "").strip(),
                   "proxy_session_id": (proxy_session_id or "").strip(),
                   "proxy_bound_at": (proxy_bound_at if proxy_bound_at is not None
                                      else (now if (proxy or proxy_session_id) else None)),
                   "ip_history": list(ip_history or [])[-IP_HISTORY_LIMIT:],
                   "ip_drift": bool(ip_drift),
                   "state": state if state in VALID_STATES else "imported",
                   "state_reason": (state_reason or "")[:300],
                   "state_at": now,
                   "consecutive_failures": int(consecutive_failures or 0),
                   "fingerprint": fp,
                   "fingerprint_hash": fingerprint_hash(fp),
                   "last_renew_type": (last_renew_type or ""),
                   "last_renew_at": last_renew_at}
            self.accounts.append(acc)
            _write(self.cfg.accounts_file, self.accounts)
            return acc

    def find_by_profile_id(self, profile_id: str) -> dict | None:
        """按接入契约 v2 的 profile_id 查已存在账号（幂等导入用）。"""
        pid = (profile_id or "").strip()
        if not pid:
            return None
        with _LOCK:
            for a in self.accounts:
                if (a.get("profile_id") or "").strip() == pid:
                    return a
        return None

    def find_conflicts(self, exit_ip: str = "", proxy_session_id: str = "",
                       exclude_id: str | None = None) -> dict:
        """冲突查询：返回与给定 exit_ip / proxy_session_id 相同的其他账号 ID 列表。

        只统计启用账号（enabled 缺省视为启用）：被管理员禁用的账号不占用出口 IP 台账。
        """
        ip = normalize_exit_ip(exit_ip)
        sid = (proxy_session_id or "").strip()
        out = {"exit_ip": [], "proxy_session_id": []}
        if not ip and not sid:
            return out
        with _LOCK:
            for a in self.accounts:
                if exclude_id and a["id"] == exclude_id:
                    continue
                if not a.get("enabled", True):
                    continue
                if ip and normalize_exit_ip(a.get("exit_ip")) == ip:
                    out["exit_ip"].append(a["id"])
                if sid and (a.get("proxy_session_id") or "").strip() == sid:
                    out["proxy_session_id"].append(a["id"])
        return out

    def is_schedulable(self, acc: dict) -> bool:
        """pick_account 是否可把该账号交出去：排除禁用 / 过期 / IP 漂移 / 代理异常 / 强制代理下缺代理。"""
        if not acc or not acc.get("enabled", True) or not acc.get("cookies"):
            return False
        state = acc.get("state") or ("healthy" if acc.get("ok") is True else "imported")
        if state in UNUSABLE_STATES or acc.get("ip_drift"):
            return False
        if getattr(self.cfg, "require_proxy", False) and not acc.get("proxy"):
            return False
        return True

    def mark_state(self, aid: str, state: str, reason: str = "") -> dict | None:
        """显式记录账号状态（如 proxy_error / ip_drift / disabled）。

        state 必须是 VALID_STATES 之一，否则抛 ValueError。
        disabled 是管理员意图：账号处于 disabled 时不会被 proxy_error 等运行态错误覆盖
        （重新启用走 PATCH /admin/accounts/{id} 的 enabled=true 路径）。
        """
        if state not in VALID_STATES:
            raise ValueError(f"invalid account state: {state!r} (allowed: {', '.join(VALID_STATES)})")
        with _LOCK:
            now_ts = int(time.time())
            for a in self.accounts:
                if a["id"] == aid:
                    if a.get("state") == "disabled" and state != "disabled":
                        return a
                    a["state"] = state
                    a["state_reason"] = (reason or "")[:300]
                    a["state_at"] = now_ts
                    _write(self.cfg.accounts_file, self.accounts)
                    return a
        return None

    def append_ip_history(self, aid: str, entry: dict) -> dict | None:
        """追加一条出口 IP 检测记录（保留最近 IP_HISTORY_LIMIT 条）。"""
        with _LOCK:
            for a in self.accounts:
                if a["id"] == aid:
                    hist = list(a.get("ip_history") or [])
                    hist.append(dict(entry or {}))
                    a["ip_history"] = hist[-IP_HISTORY_LIMIT:]
                    _write(self.cfg.accounts_file, self.accounts)
                    return a
        return None

    @staticmethod
    def public_account(account: dict) -> dict:
        item = {k: v for k, v in account.items() if k not in ("cookies", "proxy")}
        item["proxy"] = public_proxy(account.get("proxy"))
        item["cookie_count"] = len(account.get("cookies", {}))
        return item

    def list_accounts(self) -> list[dict]:
        with _LOCK:
            now = int(time.time())
            out = []
            for a in self.accounts:
                item = self.public_account(a)
                ck = a.get("cookies") or {}
                ce = a.get("cookies_exp") or {}
                if _is_pos(ce.get("hatch_vml")) or _is_pos(ce.get("hatch_sess")):
                    item["expires_at"] = account_expiry(
                        ce, a.get("expiry_anchor") or a.get("created_at"))
                item["vml_expires_at"] = int(ce["hatch_vml"]) if _is_pos(ce.get("hatch_vml")) else None
                item["sess_expires_at"] = int(ce["hatch_sess"]) if _is_pos(ce.get("hatch_sess")) else None
                item["onetap_expires_at"] = int(ce[ONE_TAP_COOKIE]) if _is_pos(ce.get(ONE_TAP_COOKIE)) else None
                item["device_expires_at"] = int(ce[DEVICE_COOKIE]) if _is_pos(ce.get(DEVICE_COOKIE)) else None
                item["one_tap_ready"] = bool(ck.get(ONE_TAP_COOKIE)) and (
                    not _is_pos(ce.get(ONE_TAP_COOKIE)) or int(ce[ONE_TAP_COOKIE]) > now
                )
                item["one_tap_due"] = needs_one_tap_renewal(ck, ce, now)
                item["cookie_count"] = len(ck)
                item["essential_ok"] = all(ck.get(n) for n in ESSENTIAL_COOKIES)
                # 有效期是 hatch_vml 的实测 expires，还是按「2 天寿命」推算的
                item["expires_estimated"] = not _is_pos(ce.get("hatch_vml"))
                vts = self._prune_video_ts(a, now)
                v_until = int(a.get("video_cooldown_until") or 0)
                item["video_24h_count"] = len(vts)
                item["video_next_slot_at"] = (min(vts) + 86400) if vts else None
                item["video_cooldown_until"] = v_until if v_until > now else None
                item["video_cooldown_left"] = max(0, v_until - now)
                item["video_cooldown_reason"] = (a.get("video_cooldown_reason") or "") if v_until > now else ""
                out.append(item)
            return out

    def delete_account(self, aid: str) -> bool:
        with _LOCK:
            n = len(self.accounts)
            self.accounts = [a for a in self.accounts if a["id"] != aid]
            _write(self.cfg.accounts_file, self.accounts)
            return len(self.accounts) != n

    VIDEO_WINDOW_SEC = 86400
    VIDEO_QUOTA_MIN_COOLDOWN = 1800      # 至少冷却 30 分钟
    VIDEO_QUOTA_MAX_COOLDOWN = 6 * 3600  # 单次最长冷却 6 小时后自动复探
    VIDEO_QUOTA_BUFFER_SEC = 300         # 超过 24h 最旧记录再多留 5 分钟缓冲
    VIDEO_TIMEOUT_SHORT_COOLDOWN = 1200  # 新号偶发超时冷却 20 分钟
    VIDEO_TIMEOUT_HIGH_USAGE = 25        # 24h 已跑 >=25 条再超时视为大概率额度满

    @classmethod
    def _prune_video_ts(cls, acc: dict, now: float | None = None) -> list[int]:
        cur = int(now if now is not None else time.time())
        cutoff = cur - cls.VIDEO_WINDOW_SEC
        raw = acc.get("video_timestamps") or []
        cleaned = sorted(int(x) for x in raw if isinstance(x, (int, float)) and int(x) > cutoff)
        return cleaned

    def is_video_cooling(self, acc: dict, now: float | None = None) -> bool:
        cur = now if now is not None else time.time()
        return (acc.get("video_cooldown_until") or 0) > cur

    def earliest_video_cooldown(self, exclude_ids: set[str] | None = None) -> int | None:
        with _LOCK:
            now = int(time.time())
            excl = set(exclude_ids or [])
            live = [a for a in self.accounts
                    if self.is_schedulable(a)
                    and a.get("ok") is not False and a["id"] not in excl]
            if not live:
                return None
            if any((a.get("video_cooldown_until") or 0) <= now for a in live):
                return 0
            return min(int(a.get("video_cooldown_until") or 0) for a in live)

    def has_non_cooling_video_account(self, exclude_ids: set[str] | None = None) -> bool:
        with _LOCK:
            now = time.time()
            excl = set(exclude_ids or [])
            return any(
                self.is_schedulable(a)
                and a.get("ok") is not False
                and a["id"] not in excl
                and (a.get("video_cooldown_until") or 0) <= now
                for a in self.accounts
            )

    def record_video_success(self, aid: str):
        with _LOCK:
            now = int(time.time())
            for a in self.accounts:
                if a["id"] == aid:
                    vts = self._prune_video_ts(a, now)
                    vts.append(now)
                    a["video_timestamps"] = vts
                    a["video_cooldown_until"] = 0
                    a["video_cooldown_reason"] = ""
                    a["video_quota_streak"] = 0
                    a["video_timeout_streak"] = 0
                    break
            _write(self.cfg.accounts_file, self.accounts)

    def mark_video_cooldown(self, aid: str, reason: str, mode: str = "quota") -> int:
        with _LOCK:
            now = int(time.time())
            until = now + self.VIDEO_QUOTA_MIN_COOLDOWN
            for a in self.accounts:
                if a["id"] != aid:
                    continue
                vts = self._prune_video_ts(a, now)
                a["video_timestamps"] = vts
                rolling_wake = (min(vts) + self.VIDEO_WINDOW_SEC + self.VIDEO_QUOTA_BUFFER_SEC) if vts else 0

                if mode == "quota":
                    streak = int(a.get("video_quota_streak") or 0) + 1
                    a["video_quota_streak"] = streak
                    esc = (3600, 7200, 14400, 21600)[min(streak - 1, 3)]
                    if streak == 1 and rolling_wake > now:
                        until = max(now + self.VIDEO_QUOTA_MIN_COOLDOWN,
                                    min(rolling_wake, now + self.VIDEO_QUOTA_MAX_COOLDOWN))
                    else:
                        cand = max(now + esc, rolling_wake) if rolling_wake > now else (now + esc)
                        until = min(cand, now + self.VIDEO_QUOTA_MAX_COOLDOWN)
                else:
                    t_streak = int(a.get("video_timeout_streak") or 0) + 1
                    a["video_timeout_streak"] = t_streak
                    if len(vts) >= self.VIDEO_TIMEOUT_HIGH_USAGE or t_streak >= 2:
                        if rolling_wake > now:
                            until = max(now + 3600, min(rolling_wake, now + self.VIDEO_QUOTA_MAX_COOLDOWN))
                        else:
                            until = now + (3600 if t_streak == 1 else 7200)
                    else:
                        until = now + self.VIDEO_TIMEOUT_SHORT_COOLDOWN

                a["video_cooldown_until"] = int(until)
                a["video_cooldown_reason"] = (reason or "")[:200]
                wake_str = time.strftime("%H:%M", time.localtime(until))
                tag = "额度冷却" if mode == "quota" else "超时冷却"
                a["ok"] = True
                a["note"] = f"⏳ 视频{tag}至 {wake_str}（24h已出 {len(vts)} 条）: {(reason or '')[:140]}"
                a["checked_at"] = now
                break
            _write(self.cfg.accounts_file, self.accounts)
            return int(until)

    def clear_video_cooldown(self, aid: str) -> bool:
        with _LOCK:
            now = int(time.time())
            changed = False
            for a in self.accounts:
                if a["id"] == aid:
                    a["video_cooldown_until"] = 0
                    a["video_cooldown_reason"] = ""
                    a["video_quota_streak"] = 0
                    a["video_timeout_streak"] = 0
                    a["video_cooldown_cleared_at"] = now
                    if (a.get("note") or "").startswith("⏳ 视频"):
                        a["note"] = "已手动解除视频冷却"
                    changed = True
                    break
            if changed:
                _write(self.cfg.accounts_file, self.accounts)
            return changed

    def seed_video_history_from_tasks(self):
        """启动时从历史 tasks.json 自动回填各账号滚动 24h 视频次数与冷却状态。"""
        with _LOCK:
            now = int(time.time())
            cutoff = now - self.VIDEO_WINDOW_SEC
            by_acc_ok: dict[str, list[int]] = {}
            by_acc_latest: dict[str, dict] = {}
            tasks_iter = self.tasks.values() if isinstance(self.tasks, dict) else (self.tasks or [])
            for t in tasks_iter:
                if not isinstance(t, dict) or t.get("kind") != "video":
                    continue
                aid = t.get("account")
                if not aid:
                    continue
                ts = int(t.get("created_at") or 0)
                st = t.get("status")
                if st == "completed" and ts > cutoff:
                    by_acc_ok.setdefault(aid, []).append(ts)
                if st not in ("completed", "failed"):
                    continue
                err_s = str(t.get("error") or "")
                if st == "failed" and any(ign in err_s for ign in ("服务重启中断", "已取消", "另一路并行生成已先出片")):
                    continue
                prev = by_acc_latest.get(aid)
                if prev is None or ts > int(prev.get("created_at") or 0):
                    by_acc_latest[aid] = t

            changed = False
            for a in self.accounts:
                aid = a["id"]
                existing = self._prune_video_ts(a, now)
                merged = list(existing)
                for ts in sorted(by_acc_ok.get(aid, [])):
                    if not any(abs(ts - x) <= 5 for x in merged):
                        merged.append(ts)
                merged.sort()
                if merged != (a.get("video_timestamps") or []):
                    a["video_timestamps"] = merged
                    changed = True

                latest = by_acc_latest.get(aid)
                if latest and latest.get("status") == "failed":
                    fts = int(latest.get("updated_at") or latest.get("created_at") or 0)
                    cleared_at = int(a.get("video_cooldown_cleared_at") or 0)
                    cur_until = int(a.get("video_cooldown_until") or 0)
                    err_txt = str(latest.get("error") or "")
                    if now - fts <= 6 * 3600 and fts > cleared_at and cur_until <= now:
                        is_quota = any(k in err_txt for k in ("额度", "耗尽", "用完", "限额", "quota", "limit reached"))
                        is_hi_timeout = ("等待生成超时" in err_txt and len(merged) >= self.VIDEO_TIMEOUT_HIGH_USAGE)
                        if is_quota or is_hi_timeout:
                            rolling_wake = (min(merged) + self.VIDEO_WINDOW_SEC + self.VIDEO_QUOTA_BUFFER_SEC) if merged else 0
                            until = max(now + self.VIDEO_QUOTA_MIN_COOLDOWN,
                                        min(rolling_wake, now + self.VIDEO_QUOTA_MAX_COOLDOWN)) if rolling_wake > now else (fts + 2 * 3600)
                            if until > now:
                                a["video_cooldown_until"] = int(until)
                                a["video_cooldown_reason"] = err_txt[:200]
                                a["video_quota_streak"] = max(1, int(a.get("video_quota_streak") or 0))
                                wake_str = time.strftime("%H:%M", time.localtime(until))
                                a["note"] = f"⏳ 视频额度冷却至 {wake_str}（24h已出 {len(merged)} 条）: {err_txt[:130]}"
                                changed = True
            if changed:
                _write(self.cfg.accounts_file, self.accounts)

    def pick_account(self, preferred_id: str | None = None, rotate: bool = True,
                     force_rotate: bool = False, exclude_id: str | None = None,
                     exclude_ids: set[str] | list[str] | None = None,
                     record_use: bool = True, kind: str | None = None) -> dict | None:
        """选择可用账号：视频任务自动跳过处于 24h 额度冷却的账号，并优先按 24h 已出片数最少均摊负载。
        exclude_ids: 需要排除的账号 ID 集合（例如正在被其他并发线程占用或本次已尝试失败的账号）。"""
        with _LOCK:
            now = time.time()
            live = [a for a in self.accounts if self.is_schedulable(a)]
            if not live:
                return None
            blocked = set(exclude_ids or [])
            if exclude_id:
                blocked.add(exclude_id)
            if blocked:
                available = [a for a in live if a["id"] not in blocked]
                if available:
                    live = available
                elif exclude_ids is not None:
                    return None
                elif len(live) > 1:
                    live = [a for a in live if a["id"] != exclude_id] or live

            is_video = (kind == "video")
            if is_video:
                ready = [a for a in live if a.get("ok") is not False and (a.get("video_cooldown_until") or 0) <= now]
                if not ready:
                    return None
                candidates = ready
            else:
                if preferred_id and not rotate and not force_rotate:
                    for a in live:
                        if a["id"] == preferred_id and a.get("ok") is not False:
                            self._sticky_id = preferred_id
                            self._sticky_count = 1
                            if record_use:
                                a["last_used"] = now
                                a["use_count"] = a.get("use_count", 0) + 1
                                _write(self.cfg.accounts_file, self.accounts)
                            return a
                healthy = [a for a in live if a.get("ok") is not False]
                candidates = healthy if healthy else live

            if is_video:
                candidates.sort(key=lambda a: (
                    len(self._prune_video_ts(a, now)),
                    a.get("last_used") or 0.0,
                    a.get("use_count") or 0,
                ))
            else:
                candidates.sort(key=lambda a: (a.get("last_used") or 0.0, a.get("use_count") or 0))

            acc = candidates[0]
            self._sticky_id = acc["id"]
            self._sticky_count = 1
            if record_use:
                acc["last_used"] = now
                acc["use_count"] = acc.get("use_count", 0) + 1
                _write(self.cfg.accounts_file, self.accounts)
            return acc

    def touch_keepalive(self, aid: str, ok: bool | None = True, note: str = ""):
        """ok=None 仅记录未确认的检测；保留上次账号状态、成功保活时间和有效期。

        契约 v2 状态机：
          ok=True  → state=healthy（ip_drift 为真或 state=disabled 时保持不变），consecutive_failures=0
          ok=False → state=expired（state 为 disabled / ip_drift 时保留原 state，只记 note 与失败计数），
                     consecutive_failures+=1
          ok=None  → 当前 state 不在 {expired, disabled, ip_drift, proxy_error} 时置 degraded，
                     consecutive_failures+=1；其余状态与 ok 原样保留
        """
        with _LOCK:
            now_ts = int(time.time())
            for a in self.accounts:
                if a["id"] == aid:
                    if ok is not None:
                        a["ok"] = ok
                    if ok is True:
                        a["last_keepalive"] = now_ts
                        # ponytail: 只信实际 Cookie 到期时间或原导入锚点，不凭检测成功虚推 48h。
                        a["expires_at"] = account_expiry(
                            a.get("cookies_exp"), a.get("expiry_anchor") or a.get("created_at"))
                        a["consecutive_failures"] = 0
                        if not a.get("ip_drift") and a.get("state") != "disabled":
                            if a.get("state") != "healthy":
                                a["state"] = "healthy"
                                a["state_at"] = now_ts
                            a["state_reason"] = ""
                    elif ok is False:
                        # disabled（管理员禁用）与 ip_drift（出口漂移）不被认证失败覆盖成 expired；
                        # ip_drift 保持后仍由 _exit_ip_check_sync 按 state=="ip_drift" 清 drift。
                        if a.get("state") not in ("disabled", "ip_drift"):
                            a["state"] = "expired"
                            a["state_reason"] = (note or "keepalive auth failed")[:300]
                            a["state_at"] = now_ts
                        a["consecutive_failures"] = int(a.get("consecutive_failures") or 0) + 1
                    else:
                        cur = a.get("state") or ("healthy" if a.get("ok") is True else "imported")
                        if cur not in ("expired", "disabled", "ip_drift", "proxy_error"):
                            a["state"] = "degraded"
                            a["state_reason"] = (note or "")[:300]
                            a["state_at"] = now_ts
                        a["consecutive_failures"] = int(a.get("consecutive_failures") or 0) + 1
                    if note:
                        a["note"] = note[:300]
                    a["checked_at"] = now_ts
            _write(self.cfg.accounts_file, self.accounts)

    def mark(self, aid: str, ok: bool, note: str = ""):
        with _LOCK:
            for a in self.accounts:
                if a["id"] == aid:
                    a["ok"] = ok
                    a["note"] = note[:300]
                    a["checked_at"] = int(time.time())
            _write(self.cfg.accounts_file, self.accounts)

    def get_account(self, aid: str) -> dict | None:
        with _LOCK:
            for a in self.accounts:
                if a["id"] == aid:
                    return a
            return None

    def update_account(self, aid: str, **kw) -> dict | None:
        """更新标签 / 启用状态 / cookies / 有效期等；值为 None 的字段跳过。

        传了 cookies_exp 会自动重算 expires_at，不用调用方自己算。
        估算锚点 expiry_anchor 的维护规则（避免有效期被反复虚推）：
          - 读到了 hatch_vml 的真实 expires  -> 清空锚点，直接用真值；
          - 读不到且锚点为空                -> 把锚点钉在当下（只钉一次）；
          - 补入全新会话 cookie（重登）      -> 调用方显式传 expiry_anchor=now 重置。
        """
        with _LOCK:
            for a in self.accounts:
                if a["id"] == aid:
                    if "cookies" in kw and kw["cookies"] is not None:
                        kw["cookies"], _ = clean_auth_cookies(kw["cookies"], None)
                    if "cookies_exp" in kw and kw["cookies_exp"] is not None:
                        _, kw["cookies_exp"] = clean_auth_cookies(None, kw["cookies_exp"])
                    for k, v in kw.items():
                        if v is not None or k == "ok":
                            a[k] = v
                    if "cookies_exp" in kw and kw["cookies_exp"] is not None:
                        ce = a["cookies_exp"]
                        if _is_pos(ce.get("hatch_vml")):
                            a["expiry_anchor"] = None
                        elif not a.get("expiry_anchor"):
                            a["expiry_anchor"] = int(time.time())
                        a["expires_at"] = account_expiry(
                            ce, a.get("expiry_anchor") or a.get("created_at"))
                    _write(self.cfg.accounts_file, self.accounts)
                    return a
        return None

    def stats(self) -> dict:
        with _LOCK:
            now = int(time.time())
            total = len(self.accounts)
            enabled = sum(1 for a in self.accounts if a.get("enabled", True))
            bad = sum(1 for a in self.accounts
                      if a.get("enabled", True) and a.get("ok") is False)
            healthy = sum(1 for a in self.accounts
                          if a.get("enabled", True) and a.get("ok") is True)
            expiring = sum(1 for a in self.accounts
                           if a.get("enabled", True)
                           and a.get("expires_at")
                           and a["expires_at"] - now < 3 * 86400)
            expired = sum(1 for a in self.accounts
                          if a.get("enabled", True)
                          and a.get("expires_at") and a["expires_at"] <= now)
            return {"total": total, "enabled": enabled, "disabled": total - enabled,
                    "healthy": healthy, "error": bad,
                    "expiring": expiring, "expired": expired}

    # ---------- 任务 ----------
    def create_task(self, kind: str, prompt: str) -> dict:
        with _LOCK:
            tid = "task_" + uuid.uuid4().hex[:20]
            t = {"id": tid, "object": "task", "kind": kind, "prompt": prompt,
                 "status": "queued", "created_at": int(time.time()),
                 "updated_at": int(time.time()), "result": None, "error": None}
            self.tasks[tid] = t
            _write(self.cfg.tasks_file, self.tasks)
            self._last_task_disk_write = time.monotonic()
            return t

    def update_task(self, tid: str, **kw):
        with _LOCK:
            t = self.tasks.get(tid)
            if not t:
                return None
            old_progress = t.get("progress") or 0
            t.update(kw)
            t["updated_at"] = int(time.time())
            progress_only = bool(kw) and set(kw.keys()) <= {"progress", "queue_elapsed"}
            now_mono = time.monotonic()
            new_progress = t.get("progress") or 0
            should_flush = (
                not progress_only
                or abs(float(new_progress) - float(old_progress)) >= 10
                or (now_mono - self._last_task_disk_write) >= 3.0
            )
            if should_flush:
                _write(self.cfg.tasks_file, self.tasks)
                self._last_task_disk_write = now_mono
            return t

    def get_task(self, tid: str) -> dict | None:
        with _LOCK:
            return self.tasks.get(tid)

    def list_tasks(self, limit: int = 50) -> list[dict]:
        with _LOCK:
            items = sorted(self.tasks.values(),
                           key=lambda t: t.get("created_at") or 0, reverse=True)
            return items[:limit]

    def delete_task(self, tid: str) -> bool:
        with _LOCK:
            if tid in self.tasks:
                del self.tasks[tid]
                _write(self.cfg.tasks_file, self.tasks)
                return True
            return False

    def clear_tasks(self, keep: int = 0) -> int:
        with _LOCK:
            items = sorted(self.tasks.values(),
                           key=lambda t: t.get("created_at") or 0, reverse=True)
            keep_ids = {t["id"] for t in items[:keep]}
            removed = len(self.tasks) - len(keep_ids)
            self.tasks = {k: v for k, v in self.tasks.items() if k in keep_ids}
            _write(self.cfg.tasks_file, self.tasks)
            return max(0, removed)
