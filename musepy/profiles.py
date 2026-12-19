"""
一号一独立隔离 Profile 管理 + SQLite 持久化与恢复

特性：
1. IsolatedProfileContext：每次注册创建独立临时运行目录、独立 Chrome 指纹、
   随机地域一致身份信息、独立 Sticky 住宅代理和独立 waterfall_id；
   退出上下文时自动删除临时目录（跑完自动删环境）。
2. ProfileStore（SQLite）：把账号的完整环境快照（Roxy 环境 ID、Cookie、过期时间、
   代理参数、指纹、语言、姓名生日、邀请码、muse2api ID、浏览器快照）保存到本地数据库，
   随时提取与恢复。
3. driver=roxy 时，注册在 Roxy 环境内用协议 fetch 完成，不依赖 DOM 操作。
"""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import sqlite3
import tempfile
import time
import uuid
from contextlib import closing
from dataclasses import asdict, dataclass, field

from .client import MuseClient, random_dob
from .proxy_pool import ProxyAllocation, StickyProxyProvider

CHROME_IMPERSONATES = ("chrome131", "chrome124", "chrome120")

_JP_SURNAMES = (
    "佐藤", "鈴木", "高橋", "田中", "伊藤", "渡辺", "山本", "中村",
    "小林", "加藤", "吉田", "山田", "佐々木", "山口", "松本", "井上",
)
_JP_GIVEN_NAMES = (
    "翔太", "蓮", "陽翔", "湊", "悠真", "蒼", "大翔", "結衣",
    "陽菜", "葵", "凛", "咲良", "健太", "拓海", "直樹", "美咲",
)

_EN_FIRST_NAMES = (
    "Alex", "Jordan", "Taylor", "Morgan", "Casey", "Riley", "Cameron", "Avery",
    "Quinn", "Logan", "Ethan", "Lucas", "Mason", "Olivia", "Emma", "Sophia",
)
_EN_LAST_NAMES = (
    "Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller", "Davis",
    "Rodriguez", "Martinez", "Hernandez", "Lopez", "Wilson", "Anderson", "Thomas", "Clark",
)


def random_persona(country: str = "jp", lang: str | None = None) -> tuple[str, str, str, str]:
    """根据目标国家生成匹配的随机姓名、生日和默认语言 -> (first_name, last_name, dob, lang)。"""
    cc = (country or "jp").strip().lower()
    use_jp = cc in ("jp", "ja") or (lang and lang.strip().lower().startswith("ja"))
    if use_jp:
        first = random.choice(_JP_GIVEN_NAMES)
        last = random.choice(_JP_SURNAMES)
        resolved_lang = (lang or "ja").strip()
    else:
        first = random.choice(_EN_FIRST_NAMES)
        last = random.choice(_EN_LAST_NAMES)
        resolved_lang = (lang or "en").strip()
    return first, last, random_dob(1975, 2002), resolved_lang


# ---------- 指纹快照（与 muse2api 契约 v2 的 fingerprint 形状一致） ----------

LOCALE_BY_LANG: dict[str, str] = {
    "ja": "ja-JP", "en": "en-US", "zh": "zh-CN", "ko": "ko-KR", "de": "de-DE",
    "fr": "fr-FR", "es": "es-ES", "pt": "pt-BR", "ru": "ru-RU", "it": "it-IT",
}

TIMEZONE_BY_COUNTRY: dict[str, str] = {
    "jp": "Asia/Tokyo", "us": "America/Los_Angeles", "gb": "Europe/London",
    "uk": "Europe/London", "de": "Europe/Berlin", "kr": "Asia/Seoul",
    "sg": "Asia/Singapore", "hk": "Asia/Hong_Kong", "tw": "Asia/Taipei",
    "ca": "America/Toronto", "au": "Australia/Sydney",
}

DEFAULT_FINGERPRINT_VIEWPORT: dict[str, int] = {"width": 1440, "height": 900}


def platform_from_os(os_name: str) -> str:
    """Roxy/系统名 → navigator.platform（Windows→Win32，macOS→MacIntel）。"""
    o = (os_name or "").strip().lower()
    if o.startswith("mac") or o in ("darwin", "osx"):
        return "MacIntel"
    return "Win32"


def locale_from_lang(lang: str) -> str:
    """语言代码 → locale（ja→ja-JP、en→en-US、zh→zh-CN… 未知按 xx-XX 兜底）。"""
    raw = (lang or "ja").strip()
    base = raw.replace("_", "-").split("-")[0].lower()
    if base in LOCALE_BY_LANG:
        return LOCALE_BY_LANG[base]
    if len(base) == 2 and base.isalpha():
        return f"{base}-{base.upper()}"
    return "en-US"


def timezone_from_country(country: str) -> str:
    """国家代码 → IANA 时区；未知默认 Asia/Tokyo。"""
    return TIMEZONE_BY_COUNTRY.get((country or "").strip().lower(), "Asia/Tokyo")


def derive_chrome_ua(os_name: str, impersonate: str = "chrome131") -> str:
    """按 OS + impersonate（chrome131 → Chrome/131.0.0.0）推导正常 Chrome UA。"""
    m = re.search(r"(\d{2,3})", impersonate or "")
    major = m.group(1) if m else "131"
    if platform_from_os(os_name) == "MacIntel":
        return (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
        )
    return (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    )


def normalize_user_agent(user_agent: str, os_name: str, impersonate: str = "chrome131") -> str:
    """Roxy 抓到的 UA 优先；空则推导；含 HeadlessChrome 则替换为正常 Chrome。"""
    ua = (user_agent or "").strip()
    if not ua:
        return derive_chrome_ua(os_name, impersonate)
    if "HeadlessChrome" in ua:
        ua = ua.replace("HeadlessChrome", "Chrome").strip()
    return ua or derive_chrome_ua(os_name, impersonate)


def build_fingerprint(
    *,
    os_name: str = "",
    user_agent: str = "",
    impersonate: str = "chrome131",
    lang: str = "ja",
    country: str = "jp",
    viewport: dict | None = None,
) -> dict:
    """注册成功后组装与 muse2api 契约 v2 一致的指纹快照。

    形状：{os, platform, ua, lang, locale, timezone, viewport:{width, height}}。
    os 为空时按协议模式默认 "Windows"。
    """
    os_resolved = (os_name or "").strip() or "Windows"
    vp = dict(DEFAULT_FINGERPRINT_VIEWPORT)
    if isinstance(viewport, dict):
        for dim in ("width", "height"):
            try:
                n = int(viewport.get(dim))
            except (TypeError, ValueError):
                continue
            if n > 0:
                vp[dim] = n
    lang_resolved = (lang or "ja").strip() or "ja"
    return {
        "os": os_resolved,
        "platform": platform_from_os(os_resolved),
        "ua": normalize_user_agent(user_agent, os_resolved, impersonate),
        "lang": lang_resolved,
        "locale": locale_from_lang(lang_resolved),
        "timezone": timezone_from_country(country),
        "viewport": vp,
    }


@dataclass
class AccountProfile:
    """单个 Muse 账号的可恢复环境快照"""

    profile_id: str
    email: str = ""
    password: str = ""
    account_id: str = ""
    impersonate: str = "chrome131"
    lang: str = "ja"
    country: str = "jp"
    first_name: str = ""
    last_name: str = ""
    date_of_birth: str = ""
    waterfall_id: str = ""
    proxy_provider: str = ""
    proxy_country: str = ""
    proxy_session_id: str = ""
    proxy_url: str = ""
    proxy_dict: dict = field(default_factory=dict)
    cookies: dict = field(default_factory=dict)
    cookies_exp: dict = field(default_factory=dict)
    own_invite_code: str = ""
    muse2api_account_id: str = ""
    exit_ip: str = ""
    fingerprint: dict = field(default_factory=dict)
    totp_secret: str = ""
    status: str = "created"
    # ---- Roxy 浏览器环境 ----
    driver: str = ""
    roxy_profile_id: str = ""
    roxy_workspace_id: str = ""
    roxy_os: str = ""
    roxy_profile_name: str = ""
    roxy_proxy_info: dict = field(default_factory=dict)
    browser_status: str = ""
    browser_snapshot: dict = field(default_factory=dict)
    last_opened_at: int = 0
    created_at: int = 0
    updated_at: int = 0
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> AccountProfile:
        known = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in (data or {}).items() if k in known}
        return cls(**filtered)


class ProfileStore:
    """基于 SQLite 的账号 Profile 持久化与环境恢复仓库"""

    def __init__(self, db_path: str = "data/profiles.sqlite3"):
        self.db_path = db_path
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS profiles (
                    profile_id TEXT PRIMARY KEY,
                    email TEXT NOT NULL DEFAULT '',
                    account_id TEXT NOT NULL DEFAULT '',
                    muse2api_account_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'created',
                    driver TEXT NOT NULL DEFAULT '',
                    roxy_profile_id TEXT NOT NULL DEFAULT '',
                    browser_status TEXT NOT NULL DEFAULT '',
                    exit_ip TEXT NOT NULL DEFAULT '',
                    proxy_session_id TEXT NOT NULL DEFAULT '',
                    fingerprint_json TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL DEFAULT 0,
                    data_json TEXT NOT NULL
                )
                """
            )
            # 旧库兼容迁移：只补缺失列，历史数据完整保留在 data_json
            existing = {row[1] for row in conn.execute("PRAGMA table_info(profiles)").fetchall()}
            for col, ddl in (
                ("driver", "TEXT NOT NULL DEFAULT ''"),
                ("roxy_profile_id", "TEXT NOT NULL DEFAULT ''"),
                ("browser_status", "TEXT NOT NULL DEFAULT ''"),
                ("exit_ip", "TEXT NOT NULL DEFAULT ''"),
                ("proxy_session_id", "TEXT NOT NULL DEFAULT ''"),
                ("fingerprint_json", "TEXT NOT NULL DEFAULT ''"),
            ):
                if col not in existing:
                    conn.execute(f"ALTER TABLE profiles ADD COLUMN {col} {ddl}")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_profiles_email ON profiles(email)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_profiles_account_id ON profiles(account_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_profiles_muse2api ON profiles(muse2api_account_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_profiles_roxy ON profiles(roxy_profile_id)"
            )

    _SELECT_COLUMNS = (
        "profile_id, email, account_id, muse2api_account_id, status, driver, "
        "roxy_profile_id, browser_status, exit_ip, proxy_session_id, fingerprint_json, "
        "created_at, updated_at, data_json"
    )

    @staticmethod
    def _row_to_profile(row: sqlite3.Row) -> AccountProfile:
        profile = AccountProfile.from_dict(json.loads(row["data_json"] or "{}"))
        keys = set(row.keys())
        # 提升列兜底：旧 data_json 没有的字段从独立列补齐
        if "exit_ip" in keys and not profile.exit_ip:
            profile.exit_ip = str(row["exit_ip"] or "")
        if "proxy_session_id" in keys and not profile.proxy_session_id:
            profile.proxy_session_id = str(row["proxy_session_id"] or "")
        if "fingerprint_json" in keys and not profile.fingerprint:
            raw = row["fingerprint_json"] or ""
            if raw:
                try:
                    fp = json.loads(raw)
                    if isinstance(fp, dict):
                        profile.fingerprint = fp
                except (TypeError, ValueError):
                    pass
        return profile

    def save(self, profile: AccountProfile) -> AccountProfile:
        now = int(time.time())
        if not profile.created_at:
            profile.created_at = now
        profile.updated_at = now
        payload = json.dumps(profile.to_dict(), ensure_ascii=False)
        fingerprint_json = json.dumps(profile.fingerprint or {}, ensure_ascii=False)
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO profiles (
                    profile_id, email, account_id, muse2api_account_id,
                    status, driver, roxy_profile_id, browser_status,
                    exit_ip, proxy_session_id, fingerprint_json,
                    created_at, updated_at, data_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_id) DO UPDATE SET
                    email = excluded.email,
                    account_id = excluded.account_id,
                    muse2api_account_id = excluded.muse2api_account_id,
                    status = excluded.status,
                    driver = excluded.driver,
                    roxy_profile_id = excluded.roxy_profile_id,
                    browser_status = excluded.browser_status,
                    exit_ip = excluded.exit_ip,
                    proxy_session_id = excluded.proxy_session_id,
                    fingerprint_json = excluded.fingerprint_json,
                    updated_at = excluded.updated_at,
                    data_json = excluded.data_json
                """,
                (
                    profile.profile_id,
                    profile.email or "",
                    str(profile.account_id or ""),
                    str(profile.muse2api_account_id or ""),
                    profile.status or "created",
                    profile.driver or "",
                    str(profile.roxy_profile_id or ""),
                    profile.browser_status or "",
                    str(profile.exit_ip or ""),
                    str(profile.proxy_session_id or ""),
                    fingerprint_json,
                    int(profile.created_at),
                    int(profile.updated_at),
                    payload,
                ),
            )
        return profile

    def get(self, identifier: str) -> AccountProfile | None:
        key = (identifier or "").strip()
        if not key:
            return None
        with closing(self._connect()) as conn:
            row = conn.execute(
                f"""
                SELECT {self._SELECT_COLUMNS} FROM profiles
                WHERE profile_id = ? OR email = ? OR account_id = ?
                   OR muse2api_account_id = ? OR roxy_profile_id = ?
                ORDER BY updated_at DESC LIMIT 1
                """,
                (key, key, key, key, key),
            ).fetchone()
        if not row:
            return None
        return self._row_to_profile(row)

    def list_profiles(self, limit: int = 100, status: str | None = None) -> list[AccountProfile]:
        lim = max(1, int(limit))
        with closing(self._connect()) as conn:
            if status:
                rows = conn.execute(
                    f"SELECT {self._SELECT_COLUMNS} FROM profiles WHERE status = ? "
                    "ORDER BY created_at DESC LIMIT ?",
                    (status, lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT {self._SELECT_COLUMNS} FROM profiles "
                    "ORDER BY created_at DESC LIMIT ?",
                    (lim,),
                ).fetchall()
        return [self._row_to_profile(r) for r in rows]

    def used_proxy_session_ids(self) -> set[str]:
        """所有已占用过的 proxy_session_id（供 StickyProxyProvider.allocate(avoid=...) 避让）。"""
        used: set[str] = set()
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT data_json FROM profiles").fetchall()
        for r in rows:
            try:
                data = json.loads(r["data_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            sid = str(data.get("proxy_session_id") or "").strip()
            if sid:
                used.add(sid)
        return used

    def list_pending_sync(self, limit: int = 0) -> list[AccountProfile]:
        """muse2api_account_id 为空且 cookies 非空的 Profile（供 scripts/resync_muse2api.py 重放）。"""
        sql = (
            f"SELECT {self._SELECT_COLUMNS} FROM profiles "
            "WHERE muse2api_account_id = '' ORDER BY created_at ASC"
        )
        with closing(self._connect()) as conn:
            rows = conn.execute(sql).fetchall()
        out: list[AccountProfile] = []
        for r in rows:
            p = self._row_to_profile(r)
            if p.cookies:
                out.append(p)
        if limit and int(limit) > 0:
            out = out[: int(limit)]
        return out

    def delete(self, profile_id: str) -> bool:
        with closing(self._connect()) as conn, conn:
            cur = conn.execute("DELETE FROM profiles WHERE profile_id = ?", (profile_id,))
            return cur.rowcount > 0

    def export_profile(self, identifier: str, output_path: str | None = None) -> dict:
        profile = self.get(identifier)
        if not profile:
            raise KeyError(f"未找到 Profile: {identifier}")
        data = profile.to_dict()
        if output_path:
            parent = os.path.dirname(os.path.abspath(output_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(output_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        return data

    def restore_client(
        self,
        identifier: str,
        proxy_override: str | None = None,
    ) -> tuple[AccountProfile, MuseClient]:
        """从数据库加载指定账号的环境快照，构造并恢复带原指纹/代理/Cookie 的 MuseClient。"""
        profile = self.get(identifier)
        if not profile:
            raise KeyError(f"未找到 Profile: {identifier}")
        proxy = proxy_override if proxy_override is not None else (profile.proxy_url or None)
        client = MuseClient(
            proxy=proxy,
            impersonate=profile.impersonate or "chrome131",
            lang=profile.lang or "ja",
            waterfall_id=profile.waterfall_id or None,
        )
        client.account_id = profile.account_id or None
        client.load_cookies(profile.cookies or {})
        return profile, client


class IsolatedProfileContext:
    """
    单账号隔离上下文：
    - 进入时生成独立临时目录、随机指纹与人物画像、独立 Sticky 住宅代理；
    - 退出时自动删除临时目录（跑完自动删环境），不残留任何临时运行文件。
    """

    def __init__(
        self,
        proxy_provider: StickyProxyProvider | None = None,
        country: str = "jp",
        lang: str | None = None,
        impersonate: str | None = None,
        first_name: str = "",
        last_name: str = "",
        date_of_birth: str = "",
        keep_temp: bool = False,
        proxy_alloc: ProxyAllocation | None = None,
        avoid_sessions: set[str] | None = None,
    ):
        self.proxy_provider = proxy_provider
        self._proxy_override = proxy_alloc
        self.avoid_sessions = {str(x).strip() for x in (avoid_sessions or ()) if str(x).strip()}
        self.country = (country or "jp").strip().lower()
        self.lang = (lang or "").strip() or None
        self.impersonate = (impersonate or "").strip() or None
        self.first_name = (first_name or "").strip()
        self.last_name = (last_name or "").strip()
        self.date_of_birth = (date_of_birth or "").strip()
        self.keep_temp = bool(keep_temp)
        self.temp_dir: str | None = None
        self.proxy_alloc: ProxyAllocation | None = None
        self.profile: AccountProfile | None = None

    def __enter__(self) -> IsolatedProfileContext:
        profile_id = uuid.uuid4().hex[:16]
        waterfall_id = str(uuid.uuid4())
        fp = self.impersonate or random.choice(CHROME_IMPERSONATES)
        rand_first, rand_last, rand_dob, resolved_lang = random_persona(
            country=self.country, lang=self.lang
        )
        first = self.first_name or rand_first
        last = self.last_name or rand_last
        dob = self.date_of_birth or rand_dob

        self.temp_dir = tempfile.mkdtemp(prefix=f"muse-profile-{profile_id}-")
        if self._proxy_override is not None:
            self.proxy_alloc = self._proxy_override
        elif self.proxy_provider is not None:
            self.proxy_alloc = self.proxy_provider.allocate(
                country=self.country, avoid=self.avoid_sessions or None,
            )

        self.profile = AccountProfile(
            profile_id=profile_id,
            impersonate=fp,
            lang=resolved_lang,
            country=self.country,
            first_name=first,
            last_name=last,
            date_of_birth=dob,
            waterfall_id=waterfall_id,
            proxy_provider=self.proxy_alloc.provider if self.proxy_alloc else "",
            proxy_country=self.proxy_alloc.country if self.proxy_alloc else self.country,
            proxy_session_id=self.proxy_alloc.session_id if self.proxy_alloc else "",
            proxy_url=self.proxy_alloc.url if self.proxy_alloc else "",
            proxy_dict=self.proxy_alloc.to_muse2api_proxy() if self.proxy_alloc else {},
            created_at=int(time.time()),
        )
        meta_path = os.path.join(self.temp_dir, "profile.json")
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(self.profile.to_dict(), f, ensure_ascii=False, indent=2)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self.temp_dir and not self.keep_temp:
            shutil.rmtree(self.temp_dir, ignore_errors=True)


def _cli():
    import argparse

    parser = argparse.ArgumentParser(description="Muse 账号 Profile 数据库管理工具")
    parser.add_argument("--db", default="data/profiles.sqlite3", help="SQLite 数据库路径")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="列出已保存的账号 Profile")
    p_list.add_argument("--limit", type=int, default=50)
    p_list.add_argument("--status", default=None)

    p_show = sub.add_parser("show", help="查看单个 Profile 详情")
    p_show.add_argument("identifier", help="profile_id / email / account_id / muse2api_account_id")

    p_export = sub.add_parser("export", help="导出 Profile JSON 快照")
    p_export.add_argument("identifier", help="profile_id / email / account_id / muse2api_account_id")
    p_export.add_argument("output", nargs="?", default=None, help="输出 JSON 文件路径")

    p_open = sub.add_parser("open", help="从数据库恢复 Roxy 环境并检查账号状态")
    p_open.add_argument("identifier", help="profile_id / email / account_id / roxy_profile_id")
    p_open.add_argument("--config", default="config.json", help="配置文件路径")
    p_open.add_argument("--headless", action="store_true", help="无头打开")
    p_open.add_argument("--keep-open", action="store_true", help="手动操作后再回车保存快照并关闭")

    p_purge = sub.add_parser("purge", help="删除该账号的 Roxy 环境（保留数据库记录）")
    p_purge.add_argument("identifier", help="profile_id / email / account_id / roxy_profile_id")
    p_purge.add_argument("--config", default="config.json", help="配置文件路径")

    args = parser.parse_args()
    store = ProfileStore(args.db)

    if args.cmd == "list":
        items = store.list_profiles(limit=args.limit, status=args.status)
        for p in items:
            print(
                f"{p.profile_id} | {p.email or '-'} | acc={p.account_id or '-'} | "
                f"m2a={p.muse2api_account_id or '-'} | {p.country}/{p.impersonate} | "
                f"driver={p.driver or 'protocol'} roxy={p.roxy_profile_id or '-'} "
                f"browser={p.browser_status or '-'} | "
                f"proxy_sid={p.proxy_session_id or '-'} | invite={p.own_invite_code or '-'} | "
                f"pass={'yes' if p.password else 'no'} totp={'yes' if p.totp_secret else 'no'} | {p.status}"
            )
        print(f"共 {len(items)} 条 Profile")
    elif args.cmd == "show":
        p = store.get(args.identifier)
        if not p:
            raise SystemExit(f"未找到 Profile: {args.identifier}")
        print(json.dumps(p.to_dict(), ensure_ascii=False, indent=2))
    elif args.cmd == "export":
        data = store.export_profile(args.identifier, args.output)
        if args.output:
            print(f"已导出到 {args.output}")
        else:
            print(json.dumps(data, ensure_ascii=False, indent=2))
    elif args.cmd == "open":
        _cli_open(store, args)
    elif args.cmd == "purge":
        _cli_purge(store, args)


def _load_roxy_cfg(path: str) -> dict:
    import os as _os
    if not path or not _os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _cli_open(store: ProfileStore, args) -> None:
    from .client import MuseClient
    from .roxy_session import restore_roxy_session
    from .roxy_client import RoxyError

    cfg = _load_roxy_cfg(args.config)
    try:
        profile, session, transport = restore_roxy_session(
            store, args.identifier, cfg=cfg, headless=bool(args.headless)
        )
    except (RoxyError, KeyError) as e:
        raise SystemExit(f"恢复失败: {e}")
    try:
        print(f"已打开 Roxy 环境: profile={profile.profile_id} roxy={session.profile_id} email={profile.email or '-'}")
        c = MuseClient(lang=profile.lang or "ja", waterfall_id=profile.waterfall_id or None, session=transport)
        live = c.is_live()
        print(f"invite 状态: {'200 活号' if live else '401/403 或请求失败'}")
        own = c.get_own_invite_info()
        if own.get("code"):
            profile.own_invite_code = own["code"]
            print(f"自身邀请码: {own['code']}")
        if args.keep_open:
            input("可手动操作浏览器，完成后按回车保存快照并关闭...")
        snap = session.snapshot()
        if snap:
            profile.browser_snapshot = snap
            profile.cookies = snap.get("cookie_map") or profile.cookies
            profile.cookies_exp = snap.get("cookie_exp") or profile.cookies_exp
        profile.status = "active" if live else profile.status
        store.save(profile)
        print(f"快照已保存 ({len(snap.get('cookies') or [])} 个 Cookie)")
    finally:
        session.close()
        profile.browser_status = "closed"
        store.save(profile)


def _cli_purge(store: ProfileStore, args) -> None:
    from .roxy_client import RoxyBrowserClient, RoxyError

    profile = store.get(args.identifier)
    if not profile:
        raise SystemExit(f"未找到 Profile: {args.identifier}")
    if not profile.roxy_profile_id:
        raise SystemExit("该 Profile 没有保存 roxy_profile_id")
    cfg = _load_roxy_cfg(args.config)
    client = RoxyBrowserClient.from_config(cfg)
    try:
        client.close_profile(profile.roxy_profile_id)
    except RoxyError:
        pass
    client.delete_profile(profile.roxy_profile_id)
    print(f"已删除 Roxy 环境: {profile.roxy_profile_id}")
    profile.roxy_profile_id = ""
    profile.browser_status = "deleted"
    store.save(profile)


if __name__ == "__main__":
    _cli()
