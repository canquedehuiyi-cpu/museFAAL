"""
muse2api 补同步脚本：把本地已注册但尚未同步成功（muse2api_account_id 为空）的 Profile 重新推送到 muse2api。

用途：
  - 注册完成时 muse2api 不可达 / 旧版本失败 / 首次未配置 muse2api_url 的账号，事后补同步；
  - 逐条调用 Muse2ApiSync.sync_account（契约 v2；fill_invite=False，不调用 keepalive），
    成功写回 muse2api_account_id 并保存到 ProfileStore。

用法：
  python scripts/resync_muse2api.py --config config.json [--limit N] [--dry-run] [--delay 1.0]

说明：
  - muse2api_url / muse2api_key 取 config（缺省回退环境变量 MUSE2API_URL / MUSE2API_KEY）；
  - Profile 数据库路径取 config 的 profile_db_path（默认 data/profiles.sqlite3）；
  - proxy 仅在 config.sync_proxy_to_muse2api（默认 true）且 Profile 有 proxy_dict 时携带；
  - 单条失败不中断，错误摘要记入 profile.extra["muse2api_sync_error"] 并继续下一条。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from musepy.muse2api_sync import Muse2ApiSync, Muse2ApiSyncError
from musepy.profiles import ProfileStore


def _load_config(path: str) -> dict:
    if not path or not os.path.exists(path):
        raise SystemExit(f"缺少配置文件 {path}，请从 config.example.json 复制并填写，或用 --config 指定")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="把本地未同步的 Profile 补同步到 muse2api")
    ap.add_argument("--config", default="config.json", help="配置文件路径（默认 config.json）")
    ap.add_argument("--limit", type=int, default=0, help="最多处理 N 条（0 = 不限制）")
    ap.add_argument("--dry-run", action="store_true", help="只列出待同步账号，不发请求、不写库")
    ap.add_argument("--delay", type=float, default=1.0, help="两条之间的间隔秒数（默认 1.0）")
    args = ap.parse_args(argv)

    cfg = _load_config(args.config)
    url = (cfg.get("muse2api_url") or os.environ.get("MUSE2API_URL") or "").strip()
    key = (cfg.get("muse2api_key") or os.environ.get("MUSE2API_KEY") or "").strip()
    db_path = cfg.get("profile_db_path") or "data/profiles.sqlite3"
    store = ProfileStore(db_path)

    pending = store.list_pending_sync(limit=args.limit)
    print(f"[resync] 数据库: {db_path}")
    print(f"[resync] 待同步（muse2api_account_id 为空且 cookies 非空）: {len(pending)} 条")
    if not pending:
        return 0
    for i, p in enumerate(pending, 1):
        print(f"  [{i}] profile_id={p.profile_id} email={p.email or '-'} "
              f"exit_ip={p.exit_ip or '-'} cookies={len(p.cookies or {})}")

    if args.dry_run:
        print("[resync] --dry-run：不发送请求、不写库，结束")
        return 0
    if not url:
        print("[resync] 未配置 muse2api_url（或 MUSE2API_URL），无法补同步")
        return 1

    sync_proxy_enabled = bool(cfg.get("sync_proxy_to_muse2api", True))
    ok_count = 0
    fail_count = 0
    syncer = Muse2ApiSync(url, api_key=key)
    try:
        for i, p in enumerate(pending, 1):
            proxy = (p.proxy_dict or None) if sync_proxy_enabled else None
            invite_max = p.extra.get("invite_max_count") if isinstance(p.extra, dict) else None
            try:
                invite_max = int(invite_max) if invite_max else None
            except (TypeError, ValueError):
                invite_max = None
            try:
                res = syncer.sync_account(
                    label=p.email or p.profile_id,
                    cookies=p.cookies,
                    cookies_exp=p.cookies_exp or None,
                    proxy=proxy,
                    registered_at=p.created_at or None,
                    own_invite_code=p.own_invite_code or "",
                    profile_id=p.profile_id,
                    trigger_keepalive=False,
                    fill_invite=False,
                    invite_max_count=invite_max,
                    exit_ip=p.exit_ip or "",
                    proxy_country=p.proxy_country or "",
                    proxy_session_id=p.proxy_session_id or "",
                    fingerprint=p.fingerprint or None,
                )
                p.muse2api_account_id = str(res.get("account_id") or "")
                if isinstance(p.extra, dict):
                    p.extra.pop("muse2api_sync_error", None)
                store.save(p)
                ok_count += 1
                print(f"[resync] [{i}/{len(pending)}] 成功 profile_id={p.profile_id} -> "
                      f"muse2api_account_id={p.muse2api_account_id} "
                      f"deduped={'true' if res.get('deduped') else 'false'}")
            except Muse2ApiSyncError as e:
                fail_count += 1
                if not isinstance(p.extra, dict):
                    p.extra = {}
                p.extra["muse2api_sync_error"] = str(e)[:300]
                try:
                    store.save(p)
                except Exception as save_err:  # noqa: BLE001
                    print(f"[resync] 记录失败信息时写库失败: {save_err}")
                print(f"[resync] [{i}/{len(pending)}] 失败 profile_id={p.profile_id}: {e}")
            except Exception as e:  # noqa: BLE001 - 单条失败不中断
                fail_count += 1
                if not isinstance(p.extra, dict):
                    p.extra = {}
                p.extra["muse2api_sync_error"] = f"{type(e).__name__}: {e}"[:300]
                try:
                    store.save(p)
                except Exception as save_err:  # noqa: BLE001
                    print(f"[resync] 记录失败信息时写库失败: {save_err}")
                print(f"[resync] [{i}/{len(pending)}] 异常 profile_id={p.profile_id}: "
                      f"{type(e).__name__}: {e}")
            if args.delay and i < len(pending):
                time.sleep(max(0.0, float(args.delay)))
    finally:
        syncer.close()

    print(f"[resync] 完成: 成功={ok_count} 失败={fail_count} 总数={len(pending)}")
    return 0 if fail_count == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
