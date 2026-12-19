# -*- coding: utf-8 -*-
"""Muse → GPT 邮箱接力库（Neon PostgreSQL，也支持 sqlite:/// 本地测试）。

注册成功后把 Muse 邮箱、收件箱凭证、2FA secret、Profile 写入 ``registered_emails``；
GPT 项目按顺序领取 ``muse_registered`` 的邮箱继续注册，并回写 ``gpt_registered``。

配置：
    NEON_DATABASE_URL（或 config.json 的 neon_database_url）
    可选 NEON_EMAIL_TABLE，默认 registered_emails

CLI:
    python -m musepy.neon_db export --db data/profiles.sqlite3
    python -m musepy.neon_db list
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

DEFAULT_TABLE = "registered_emails"

_COLUMN_DDL = {
    "email": "TEXT NOT NULL DEFAULT ''",
    "source": "TEXT NOT NULL DEFAULT ''",
    "status": "TEXT NOT NULL DEFAULT 'pending'",
    "password": "TEXT NOT NULL DEFAULT ''",
    "account_id": "TEXT NOT NULL DEFAULT ''",
    "access_token": "TEXT NOT NULL DEFAULT ''",
    "openai_user_id": "TEXT NOT NULL DEFAULT ''",
    "plan_type": "TEXT NOT NULL DEFAULT ''",
    "totp_secret": "TEXT NOT NULL DEFAULT ''",
    "card_key": "TEXT NOT NULL DEFAULT ''",
    "invite_code": "TEXT NOT NULL DEFAULT ''",
    "invite_max_count": "INTEGER NOT NULL DEFAULT 3",
    "invite_received_count": "INTEGER NOT NULL DEFAULT 0",
    "invite_full": "INTEGER NOT NULL DEFAULT 0",
    "invite_state": "TEXT NOT NULL DEFAULT 'empty'",
    "mailbox_provider": "TEXT NOT NULL DEFAULT ''",
    "mailbox_data": "TEXT NOT NULL DEFAULT '{}'",
    "profile_data": "TEXT NOT NULL DEFAULT '{}'",
    "error": "TEXT NOT NULL DEFAULT ''",
    "created_at": "TEXT NOT NULL DEFAULT ''",
    "updated_at": "TEXT NOT NULL DEFAULT ''",
}
_JSON_COLUMNS = {"mailbox_data", "profile_data"}
_INT_DEFAULTS = {"invite_max_count": 3, "invite_received_count": 0, "invite_full": 0}
_COLUMN_DEFAULTS = {"invite_state": "empty"}
_ALLOWED_COLUMNS = set(_COLUMN_DDL) - {"email"}
_CONFIG: dict = {}


class NeonDBError(RuntimeError):
    """Neon 配置或访问失败。"""


def configure(config: dict | None = None) -> None:
    """传入 config.json 内容，以支持 config 里的 neon_database_url。"""
    global _CONFIG
    _CONFIG = dict(config or {})


def database_url() -> str:
    for key in ("NEON_DATABASE_URL", "DATABASE_URL"):
        value = str(os.environ.get(key) or "").strip()
        if value:
            return value
    value = str(_CONFIG.get("neon_database_url") or _CONFIG.get("database_url") or "").strip()
    if value:
        return value
    try:
        # 兼容项目根目录 .env
        env_path = os.path.join(os.getcwd(), ".env")
        if os.path.exists(env_path):
            for line in open(env_path, encoding="utf-8"):
                if line.startswith(("NEON_DATABASE_URL=", "DATABASE_URL=")):
                    value = line.split("=", 1)[1].strip().strip("'\"")
                    if value:
                        return value
    except Exception:
        pass
    return ""


def is_configured() -> bool:
    return bool(database_url())


def _table_name() -> str:
    raw = str(os.environ.get("NEON_EMAIL_TABLE") or DEFAULT_TABLE).strip()
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", raw):
        raise NeonDBError(f"非法表名: {raw!r}")
    return raw


def _is_postgres(url: str) -> bool:
    return url.startswith(("postgres://", "postgresql://"))


def _sqlite_path(url: str) -> str:
    if url.startswith("sqlite:///"):
        return url[len("sqlite:///"):]
    if url.startswith("sqlite://"):
        return url[len("sqlite://"):]
    return url


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _pg_dsn(url: str) -> str:
    sslmode = str(os.environ.get("NEON_SSLMODE") or "require").strip()
    if not sslmode or "sslmode=" in url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}sslmode={sslmode}"


def _connect():
    url = database_url()
    if not url:
        raise NeonDBError("未配置 NEON_DATABASE_URL")
    if _is_postgres(url):
        try:
            import psycopg2  # noqa: F401
            import psycopg2.extras  # noqa: F401
        except ImportError as exc:
            raise NeonDBError("访问 Neon 需要 psycopg2-binary") from exc
        conn = psycopg2.connect(_pg_dsn(url), connect_timeout=15)
        conn.autocommit = False
        return conn, "pg"
    path = _sqlite_path(url)
    conn = sqlite3.connect(path, timeout=20)
    conn.row_factory = sqlite3.Row
    return conn, "sqlite"


def _ensure_schema(conn, kind: str) -> None:
    table = _table_name()
    if kind == "pg":
        cols = [
            "email TEXT PRIMARY KEY",
            "source TEXT NOT NULL DEFAULT ''",
            "status TEXT NOT NULL DEFAULT 'pending'",
            "password TEXT NOT NULL DEFAULT ''",
            "account_id TEXT NOT NULL DEFAULT ''",
            "access_token TEXT NOT NULL DEFAULT ''",
            "openai_user_id TEXT NOT NULL DEFAULT ''",
            "plan_type TEXT NOT NULL DEFAULT ''",
            "totp_secret TEXT NOT NULL DEFAULT ''",
            "card_key TEXT NOT NULL DEFAULT ''",
            "invite_code TEXT NOT NULL DEFAULT ''",
            "invite_max_count INTEGER NOT NULL DEFAULT 3",
            "invite_received_count INTEGER NOT NULL DEFAULT 0",
            "invite_full BOOLEAN NOT NULL DEFAULT FALSE",
            "invite_state TEXT NOT NULL DEFAULT 'empty'",
            "mailbox_provider TEXT NOT NULL DEFAULT ''",
            "mailbox_data JSONB NOT NULL DEFAULT '{}'::jsonb",
            "profile_data JSONB NOT NULL DEFAULT '{}'::jsonb",
            "error TEXT NOT NULL DEFAULT ''",
            "created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()",
            "updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()",
        ]
        with conn.cursor() as cur:
            cur.execute(f"CREATE TABLE IF NOT EXISTS {table} ({', '.join(cols)})")
            # 兼容旧表：补齐卡密与邀请额度字段（区分 0 次与已拉满账号）
            for ddl in (
                "card_key TEXT NOT NULL DEFAULT ''",
                "invite_code TEXT NOT NULL DEFAULT ''",
                "invite_max_count INTEGER NOT NULL DEFAULT 3",
                "invite_received_count INTEGER NOT NULL DEFAULT 0",
                "invite_full BOOLEAN NOT NULL DEFAULT FALSE",
                "invite_state TEXT NOT NULL DEFAULT 'empty'",
            ):
                cur.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {ddl}")
        conn.commit()
        return
    cols = [f"{name} {ddl}" for name, ddl in _COLUMN_DDL.items()]
    conn.execute(f"CREATE TABLE IF NOT EXISTS {table} (email TEXT PRIMARY KEY, {', '.join(cols[1:])})")
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    for name, ddl in _COLUMN_DDL.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
    conn.commit()


def _encode(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return value


def _decode_row(row: dict) -> dict:
    out = dict(row)
    for key in _JSON_COLUMNS:
        val = out.get(key)
        if isinstance(val, str):
            try:
                out[key] = json.loads(val) if val.strip() else {}
            except ValueError:
                out[key] = {}
        elif val is None:
            out[key] = {}
    for key in ("created_at", "updated_at"):
        if hasattr(out.get(key), "isoformat"):
            out[key] = out[key].isoformat(timespec="seconds")
    return out


def upsert_registered_email(email: str, **fields) -> bool:
    """按 email 写入/更新一行；未提供的字段保持不变。"""
    target = str(email or "").strip().lower()
    if not target or "@" not in target:
        raise NeonDBError(f"非法邮箱: {email!r}")
    if not is_configured():
        return False
    values = {}
    for key, value in fields.items():
        if key in _ALLOWED_COLUMNS:
            values[key] = _encode(value)
    table = _table_name()
    conn, kind = _connect()
    try:
        _ensure_schema(conn, kind)
        if kind == "pg":
            with conn.cursor() as cur:
                cols = ["email"] + list(values)
                placeholders = ["%s"] * len(cols)
                update_cols = [c for c in values if c != "created_at"]
                sets = [f"{c} = EXCLUDED.{c}" for c in update_cols]
                sets.append("updated_at = NOW()")
                sql = (
                    f"INSERT INTO {table} ({', '.join(cols)}, created_at, updated_at) "
                    f"VALUES ({', '.join(placeholders)}, NOW(), NOW()) "
                    f"ON CONFLICT (email) DO UPDATE SET {', '.join(sets)}"
                )
                cur.execute(sql, [target] + [values[c] for c in values])
            conn.commit()
        else:
            now = _now_iso()
            existing = conn.execute(f"SELECT * FROM {table} WHERE email = ?", (target,)).fetchone()
            if existing is None:
                row = {"email": target}
                for col in _COLUMN_DDL:
                    if col == "email":
                        continue
                    if col in _JSON_COLUMNS:
                        row[col] = "{}"
                    elif col in _INT_DEFAULTS:
                        row[col] = _INT_DEFAULTS[col]
                    else:
                        row[col] = _COLUMN_DEFAULTS.get(col, "")
                row["status"] = "pending"
                row["created_at"] = now
                row["updated_at"] = now
                row.update(values)
                cols = list(row)
                conn.execute(
                    f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                    [row[c] for c in cols],
                )
            else:
                sets = ", ".join(f"{c} = ?" for c in values)
                if sets:
                    sets += ", "
                conn.execute(
                    f"UPDATE {table} SET {sets}updated_at = ? WHERE email = ?",
                    list(values.values()) + [now, target],
                )
            conn.commit()
        return True
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        if isinstance(exc, NeonDBError):
            raise
        raise NeonDBError(f"写入 Neon 失败: {type(exc).__name__}: {exc}") from exc
    finally:
        try:
            conn.close()
        except Exception:
            pass


def list_registered_emails(limit: int = 50, status: str | None = None) -> list[dict]:
    if not is_configured():
        return []
    table = _table_name()
    conn, kind = _connect()
    try:
        _ensure_schema(conn, kind)
        args: list = []
        if kind == "pg":
            sql = f"SELECT * FROM {table}"
            if status:
                sql += " WHERE status = %s"
                args.append(status)
            sql += " ORDER BY created_at DESC LIMIT %s"
            args.append(max(1, int(limit)))
            with conn.cursor() as cur:
                cur.execute(sql, args)
                cols = [d[0] for d in cur.description] if cur.description else []
                rows = [dict(zip(cols, r)) if isinstance(r, tuple) else dict(r) for r in cur.fetchall()]
        else:
            sql = f"SELECT * FROM {table}"
            if status:
                sql += " WHERE status = ?"
                args.append(status)
            sql += " ORDER BY created_at DESC LIMIT ?"
            args.append(max(1, int(limit)))
            rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
        return [_decode_row(r) for r in rows]
    finally:
        try:
            conn.close()
        except Exception:
            pass


def mailbox_info_from_profile(profile) -> tuple[str, dict]:
    """从 profile.extra['mailbox'] 提取 provider 和收件箱凭证。"""
    extra = getattr(profile, "extra", None) or {}
    mailbox = extra.get("mailbox") if isinstance(extra.get("mailbox"), dict) else {}
    provider = str(mailbox.get("provider") or extra.get("mailbox_provider") or "").strip().lower()
    data = dict(mailbox.get("data") or {}) if isinstance(mailbox.get("data"), dict) else {}
    for key in ("token", "id", "code_url", "otp_path", "code_path", "lease_id"):
        if mailbox.get(key) and key not in data:
            data[key] = mailbox[key]
    for key in ("token", "id", "code_url", "otp_path", "code_path", "lease_id"):
        if extra.get(key) and key not in data:
            data[key] = extra[key]
    if not provider and data.get("token"):
        provider = "tempmaillol"
    if provider == "tempmaillol":
        token = str(data.get("token") or data.get("id") or "").strip()
        if token:
            data = {"token": token, "id": str(data.get("id") or token)}
    return provider, data


def build_card_key(email: str, password: str, totp_secret: str) -> str:
    """卡密格式：邮箱-密码-2fa。"""
    return f"{email or ''}-{password or ''}-{totp_secret or ''}"


def save_account_card_to_neon(
    email: str,
    password: str,
    totp_secret: str,
    own_invite_code: str = "",
    invite_max_count: int = 3,
    config: dict | None = None,
) -> bool:
    """注册成功后立即按卡密格式写入云端数据库（不写本地文件）。"""
    if config is not None:
        configure(config)
    target = str(email or "").strip()
    if not target or "@" not in target:
        return False
    if not is_configured():
        return False
    return upsert_registered_email(
        target,
        source="muse",
        status="muse_registered",
        password=password or "",
        totp_secret=totp_secret or "",
        card_key=build_card_key(target, password, totp_secret),
        invite_code=own_invite_code or "",
        invite_max_count=max(1, int(invite_max_count or 3)),
        invite_received_count=0,
        invite_full=False,
        invite_state="empty",
    )


def save_profile_to_neon(profile, config: dict | None = None, status: str = "muse_registered") -> bool:
    """把 Muse 注册成功的 Profile 写入 Neon 接力库（含卡密与邀请额度字段）。"""
    if config is not None:
        configure(config)
    email = str(getattr(profile, "email", "") or "").strip()
    if not email or "@" not in email:
        return False
    if not is_configured():
        return False
    provider, mailbox_data = mailbox_info_from_profile(profile)
    extra = getattr(profile, "extra", None) or {}
    totp_secret = str(getattr(profile, "totp_secret", "") or extra.get("totp_secret") or "")
    password = str(getattr(profile, "password", "") or extra.get("password") or "")
    return upsert_registered_email(
        email,
        source="muse",
        status=status,
        password=password,
        account_id=str(getattr(profile, "account_id", "") or ""),
        totp_secret=totp_secret,
        card_key=build_card_key(email, password, totp_secret),
        invite_code=str(getattr(profile, "own_invite_code", "") or ""),
        invite_max_count=max(1, int(extra.get("invite_max_count") or 3)),
        mailbox_provider=provider,
        mailbox_data=mailbox_data,
        profile_data=profile.to_dict() if hasattr(profile, "to_dict") else {},
    )


def export_sqlite_profiles(db_path: str, config: dict | None = None, limit: int = 5000) -> dict:
    """把已有本地 SQLite profiles 导出到 Neon，返回统计。"""
    from musepy.profiles import ProfileStore

    store = ProfileStore(db_path)
    profiles = store.list_profiles(limit=limit)
    stats = {"total": len(profiles), "written": 0, "skipped": 0, "failed": 0}
    for profile in profiles:
        if not profile.email or "@" not in profile.email:
            stats["skipped"] += 1
            continue
        try:
            ok = save_profile_to_neon(profile, config=config)
            if ok:
                stats["written"] += 1
            else:
                stats["skipped"] += 1
        except Exception as exc:
            stats["failed"] += 1
            print(f"[Neon] 导出失败 {profile.email}: {exc}", file=sys.stderr)
    return stats


def normalized_invite_state(row: dict) -> str:
    """按邀请额度字段归一化账号类型：empty（0 次）/ partial（部分）/ full（已拉满）。"""
    cnt = max(0, int(row.get("invite_received_count") or 0))
    cap = max(1, int(row.get("invite_max_count") or 3))
    raw = str(row.get("invite_state") or "").strip().lower()
    full = bool(row.get("invite_full")) or raw == "full" or cnt >= cap
    if full:
        return "full"
    if cnt > 0 or raw == "partial":
        return "partial"
    return "empty"


def _matches_state(row: dict, state: str) -> bool:
    kind = normalized_invite_state(row)
    if state == "all":
        return True
    if state == "unfilled":
        return kind != "full"
    return kind == state


def list_accounts_for_export(
    limit: int = 100,
    state: str = "all",
    status: str | None = None,
    source: str | None = None,
    order: str = "asc",
) -> tuple[list[dict], int]:
    """直接从远端数据库按类型批量提取账号。

    state: all / empty / partial / full / unfilled（未拉满 = empty + partial）
    返回 (匹配的账号行, 因卡密不完整被跳过的行数)。数据库只在本地访问，凭据不外发。
    """
    if not is_configured():
        return [], 0
    table = _table_name()
    direction = "DESC" if str(order or "asc").lower() == "desc" else "ASC"
    conn, kind = _connect()
    try:
        _ensure_schema(conn, kind)
        args: list = []
        where: list[str] = []
        ph = "%s" if kind == "pg" else "?"
        if status:
            where.append(f"status = {ph}")
            args.append(status)
        if source:
            where.append(f"source = {ph}")
            args.append(source)
        sql = f"SELECT * FROM {table}"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += f" ORDER BY created_at {direction}"
        if kind == "pg":
            with conn.cursor() as cur:
                cur.execute(sql, args)
                cols = [d[0] for d in cur.description] if cur.description else []
                rows = [dict(zip(cols, r)) if isinstance(r, tuple) else dict(r) for r in cur.fetchall()]
        else:
            rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
        rows = [_decode_row(r) for r in rows]
    finally:
        try:
            conn.close()
        except Exception:
            pass

    selected: list[dict] = []
    skipped = 0
    for row in rows:
        if not _matches_state(row, state):
            continue
        key = account_card_key(row)
        if not key:
            skipped += 1
            continue
        selected.append(row)
        if limit and limit > 0 and len(selected) >= limit:
            break
    return selected, skipped


def account_card_key(row: dict) -> str:
    """取账号卡密（优先 card_key 字段，否则按 邮箱-密码-2fa 组装）；不完整返回空。"""
    key = str(row.get("card_key") or "").strip()
    if key:
        return key
    email = str(row.get("email") or "").strip()
    password = str(row.get("password") or "").strip()
    secret = str(row.get("totp_secret") or "").strip()
    if email and password and secret:
        return build_card_key(email, password, secret)
    return ""


def render_card_export(rows: list[dict], fmt: str = "txt") -> str:
    """把账号渲染成卡密导出文本：txt（每行一条）/ csv（dujiao-next 导入格式）/ json。"""
    fmt = str(fmt or "txt").lower()
    if fmt == "json":
        items = []
        for row in rows:
            items.append(
                {
                    "email": str(row.get("email") or ""),
                    "card_key": account_card_key(row),
                    "invite_state": normalized_invite_state(row),
                    "invite_received_count": int(row.get("invite_received_count") or 0),
                    "invite_max_count": int(row.get("invite_max_count") or 3),
                    "invite_full": normalized_invite_state(row) == "full",
                    "status": str(row.get("status") or ""),
                }
            )
        return json.dumps(items, ensure_ascii=False, indent=2)
    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(["secret"])
        for row in rows:
            writer.writerow([account_card_key(row)])
        return buf.getvalue()
    return "".join(account_card_key(row) + "\n" for row in rows)


def push_cards_to_dujiao(
    card_keys: list[str],
    base_url: str,
    admin_token: str,
    product_id: int,
    sku_id: int = 0,
    batch_no: str = "",
    note: str = "",
    chunk_size: int = 200,
    timeout: int = 60,
) -> dict:
    """通过 dujiao-next 管理 API 批量录入卡密（Bearer dj_admin_ 令牌）。"""
    url = str(base_url or "").rstrip("/") + "/api/v1/admin/card-secrets/batch"
    token = str(admin_token or "").strip()
    stats = {"total": len(card_keys), "created": 0, "batches": 0, "failed": 0}
    size = max(1, int(chunk_size or 200))
    for start in range(0, len(card_keys), size):
        chunk = card_keys[start:start + size]
        body: dict = {
            "product_id": int(product_id),
            "secrets": chunk,
            "deduplicate": True,
        }
        if sku_id:
            body["sku_id"] = int(sku_id)
        if batch_no:
            body["batch_no"] = batch_no
        if note:
            body["note"] = note
        req = urllib.request.Request(
            url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
            except ValueError:
                payload = {}
            created = 0
            data = payload.get("data") if isinstance(payload, dict) else None
            if isinstance(data, dict):
                try:
                    created = int(data.get("created") or 0)
                except (TypeError, ValueError):
                    created = 0
            if not created:
                created = len(chunk)
            stats["created"] += created
            stats["batches"] += 1
        except urllib.error.HTTPError as exc:
            stats["failed"] += len(chunk)
            print(f"[dujiao] 批次 {start // size + 1} 失败: HTTP {exc.code}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            stats["failed"] += len(chunk)
            print(f"[dujiao] 批次 {start // size + 1} 失败: {type(exc).__name__}", file=sys.stderr)
    return stats


def _main() -> int:
    parser = argparse.ArgumentParser(description="Muse Neon 邮箱接力库工具")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_export = sub.add_parser("export", help="把本地 SQLite profiles 导出到 Neon")
    p_export.add_argument("--db", default="data/profiles.sqlite3")
    p_export.add_argument("--config", default="config.json")
    p_export.add_argument("--limit", type=int, default=5000)
    p_list = sub.add_parser("list", help="查看 Neon 中的记录")
    p_list.add_argument("--limit", type=int, default=50)
    p_list.add_argument("--status", default=None)
    p_list.add_argument("--config", default="config.json")
    p_cards = sub.add_parser("cards", help="直接从云端数据库按类型批量提取账号卡密（可推送 dujiao-next）")
    p_cards.add_argument("--state", choices=["all", "empty", "partial", "full", "unfilled"], default="all",
                         help="账号类型：all/empty(0次)/partial/full(已拉满)/unfilled(未拉满)")
    p_cards.add_argument("--status", default=None, help="按 status 过滤，如 muse_registered")
    p_cards.add_argument("--source", default=None, help="按 source 过滤，如 muse")
    p_cards.add_argument("--limit", type=int, default=100, help="最多提取数量，0 表示全部")
    p_cards.add_argument("--order", choices=["asc", "desc"], default="asc")
    p_cards.add_argument("--format", choices=["txt", "csv", "json"], default="txt")
    p_cards.add_argument("--out", default="", help="输出文件路径；不填且不推送时输出到终端")
    p_cards.add_argument("--dujiao-url", default=os.environ.get("DUJIAO_BASE_URL", ""),
                         help="dujiao-next 站点地址，默认读 DUJIAO_BASE_URL")
    p_cards.add_argument("--dujiao-token", default=os.environ.get("DUJIAO_ADMIN_TOKEN", ""),
                         help="dujiao-next 管理 API 令牌（dj_admin_...），默认读 DUJIAO_ADMIN_TOKEN")
    p_cards.add_argument("--product-id", type=int, default=0, help="dujiao-next 商品 ID；填写后直接推送")
    p_cards.add_argument("--sku-id", type=int, default=0, help="dujiao-next SKU ID（可选）")
    p_cards.add_argument("--batch-no", default="", help="dujiao-next 批次号（可选）")
    p_cards.add_argument("--note", default="", help="dujiao-next 导入备注")
    p_cards.add_argument("--chunk-size", type=int, default=200)
    p_cards.add_argument("--config", default="config.json")
    args = parser.parse_args()

    cfg = {}
    if getattr(args, "config", None) and os.path.exists(args.config):
        try:
            cfg = json.load(open(args.config, encoding="utf-8"))
        except Exception:
            cfg = {}
    configure(cfg)
    if not is_configured():
        print("未配置 NEON_DATABASE_URL", file=sys.stderr)
        return 1
    if args.cmd == "export":
        stats = export_sqlite_profiles(args.db, config=cfg, limit=args.limit)
        print(f"[Neon] 导出完成: {stats}")
        return 0 if stats["failed"] == 0 else 1
    if args.cmd == "cards":
        if args.product_id and (not args.dujiao_url or not args.dujiao_token):
            print("推送需要 --dujiao-url 与 --dujiao-token（或环境变量 DUJIAO_BASE_URL / DUJIAO_ADMIN_TOKEN）", file=sys.stderr)
            return 1
        rows, skipped = list_accounts_for_export(
            limit=args.limit,
            state=args.state,
            status=args.status,
            source=args.source,
            order=args.order,
        )
        keys = [account_card_key(r) for r in rows]
        push_mode = bool(args.product_id)
        if args.out:
            content = render_card_export(rows, args.format)
            with open(args.out, "w", encoding="utf-8") as fh:
                fh.write(content)
            print(f"[cards] 已写入 {args.out}：{len(keys)} 条", file=sys.stderr)
        elif not push_mode:
            sys.stdout.write(render_card_export(rows, args.format))
        if push_mode:
            stats = push_cards_to_dujiao(
                keys,
                base_url=args.dujiao_url,
                admin_token=args.dujiao_token,
                product_id=args.product_id,
                sku_id=args.sku_id,
                batch_no=args.batch_no,
                note=args.note,
                chunk_size=args.chunk_size,
            )
            print(
                f"[cards] 类型={args.state} 匹配={len(rows)} 跳过(卡密不完整)={skipped} "
                f"推送={stats}",
                file=sys.stderr,
            )
            return 0 if stats["failed"] == 0 else 1
        print(
            f"[cards] 类型={args.state} 匹配={len(rows)} 跳过(卡密不完整)={skipped}",
            file=sys.stderr,
        )
        return 0
    rows = list_registered_emails(limit=args.limit, status=args.status)
    for row in rows:
        print(
            f"{row.get('email')} | {row.get('source')}/{row.get('status')} | "
            f"provider={row.get('mailbox_provider') or '-'} | "
            f"totp={'yes' if row.get('totp_secret') else 'no'} | "
            f"account_id={row.get('account_id') or '-'}"
        )
    print(f"共 {len(rows)} 条")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
