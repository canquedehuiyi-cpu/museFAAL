#!/usr/bin/env python3
"""Offline backup tool for muse2api (stdlib only, cross-platform).

Creates ``muse2api-backup-YYYYmmdd-HHMMSS.zip`` containing:

  manifest.json          generated_at / source / per-file path + size + sha256
  data/accounts.json     account pool (cookies are stored in plaintext by muse2api)
  data/tasks.json        task history (if present)
  profiles/<relative>    the browser profile root, when --profile-root exists/is given

Never includes .env or any other secret/config file: the data files and the profile
root are the only sources. The zip is written to ``<name>.zip.tmp`` first and moved
into place atomically (0600 on POSIX), then re-read and verified against the
manifest. Oldest backups beyond ``--keep`` are deleted after a successful verify.

Usage:
  python tools/muse2api_backup.py --home /opt/muse2api \\
      --profile-root /home/ubuntu/muse2api-profiles --out /var/backups/muse2api --keep 7

Defaults: --home=$MUSE2API_HOME (or cwd), --profile-root=$MUSE2API_PROFILE_ROOT,
--out=<home>/backups, --keep=7. Prints a JSON summary on stdout (path, bytes,
sha256, files, removed, ...) and exits 1 when there is nothing to back up or the
backup fails verification.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import sys
import time
import zipfile

PREFIX = "muse2api-backup-"
DATA_FILES = ("data/accounts.json", "data/tasks.json")
PROFILE_PREFIX = "profiles/"


class BackupError(RuntimeError):
    """Expected, user-facing failure (exit code 1)."""


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except Exception:  # noqa: BLE001 - older/odd streams: keep default
            pass


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_within(path: str, parent: str) -> bool:
    try:
        return os.path.commonpath([os.path.abspath(path), os.path.abspath(parent)]) == os.path.abspath(parent)
    except ValueError:  # different drives on Windows
        return False


def _collect_sources(home: str, profile_root: str | None, out_dir: str) -> list[tuple[str, str]]:
    """Return [(arcname, absolute path)] for every file that goes into the backup."""
    sources: list[tuple[str, str]] = []
    for rel in DATA_FILES:
        path = os.path.join(home, *rel.split("/"))
        if os.path.isfile(path):
            sources.append((rel, path))
    if profile_root and os.path.isdir(profile_root):
        for dirpath, dirnames, filenames in os.walk(profile_root, followlinks=False):
            # never recurse into the backup output dir when it lives under profile_root
            dirnames[:] = sorted(d for d in dirnames
                                 if not _is_within(os.path.join(dirpath, d), out_dir))
            for name in sorted(filenames):
                full = os.path.join(dirpath, name)
                if os.path.islink(full) or not os.path.isfile(full):
                    continue
                rel = os.path.relpath(full, profile_root).replace(os.sep, "/")
                sources.append((PROFILE_PREFIX + rel, full))
    return sources


def _backup_name(ts: float) -> str:
    return PREFIX + time.strftime("%Y%m%d-%H%M%S", time.gmtime(ts)) + ".zip"


def _iso_utc(ts: float) -> str:
    return datetime.datetime.fromtimestamp(int(ts), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def verify_backup(zip_path: str) -> dict:
    """Re-read a backup zip and verify it matches its embedded manifest.json."""
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                raise BackupError(f"zip integrity check failed at entry: {bad}")
            try:
                manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            except KeyError as exc:
                raise BackupError("manifest.json missing from backup") from exc
            entries = manifest.get("files")
            if not isinstance(entries, list) or not entries:
                raise BackupError("manifest.json has no files list")
            listed = set()
            for entry in entries:
                name = entry.get("path")
                if not isinstance(name, str) or not name or name == "manifest.json":
                    raise BackupError(f"invalid manifest entry: {entry!r}")
                if name in listed:
                    raise BackupError(f"duplicate manifest entry: {name}")
                listed.add(name)
                try:
                    data = zf.read(name)
                except KeyError as exc:
                    raise BackupError(f"file listed in manifest is missing from zip: {name}") from exc
                if len(data) != entry.get("size"):
                    raise BackupError(f"size mismatch for {name}")
                if hashlib.sha256(data).hexdigest() != entry.get("sha256"):
                    raise BackupError(f"sha256 mismatch for {name}")
            extra = set(zf.namelist()) - listed - {"manifest.json"}
            if extra:
                raise BackupError(f"zip has entries not listed in manifest: {sorted(extra)}")
            return manifest
    except zipfile.BadZipFile as exc:
        raise BackupError(f"not a valid zip file: {exc}") from exc


def create_backup(home: str, profile_root: str | None = None, out: str | None = None,
                  keep: int = 7) -> dict:
    home = os.path.abspath(home)
    if not os.path.isdir(home):
        raise BackupError(f"home directory not found: {home}")
    profile_root = os.path.abspath(profile_root) if profile_root else None
    out_dir = os.path.abspath(out or os.path.join(home, "backups"))
    keep = max(1, int(keep or 1))

    sources = _collect_sources(home, profile_root, out_dir)
    if not sources:
        raise BackupError(
            "no backup targets found (missing data/accounts.json, data/tasks.json"
            + (" and empty profile_root)" if profile_root else "; pass --profile-root to include profiles)"))

    os.makedirs(out_dir, exist_ok=True)
    ts = time.time()
    target = os.path.join(out_dir, _backup_name(ts))
    # Two backups in the same second must not clobber each other: wait for the next stamp.
    for _ in range(40):
        if not os.path.exists(target):
            break
        time.sleep(0.25)
        ts = time.time()
        target = os.path.join(out_dir, _backup_name(ts))
    if os.path.exists(target):
        raise BackupError(f"backup target already exists: {target}")

    manifest = {
        "tool": "muse2api_backup",
        "manifest_version": 1,
        "generated_at": _iso_utc(ts),
        "generated_at_unix": int(ts),
        "source": {"home": home, "profile_root": profile_root},
        "files": [{"path": arc, "size": os.path.getsize(path), "sha256": _sha256_file(path)}
                  for arc, path in sources],
    }

    tmp = target + ".tmp"
    try:
        if os.path.exists(tmp):
            os.remove(tmp)
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=1))
            for arc, path in sources:
                zf.write(path, arc)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    if os.name == "posix":
        os.chmod(target, 0o600)

    # verify the finished archive against its manifest before declaring success
    try:
        verify_backup(target)
    except Exception:
        try:
            os.remove(target)
        except OSError:
            pass
        raise

    # retention: keep the newest <keep> archives (names embed UTC timestamp, sort == age)
    removed: list[str] = []
    candidates = sorted(n for n in os.listdir(out_dir)
                        if n.startswith(PREFIX) and n.endswith(".zip"))
    for name in candidates[:-keep]:
        path = os.path.join(out_dir, name)
        try:
            os.remove(path)
            removed.append(path)
        except OSError:
            pass

    return {
        "path": target,
        "bytes": os.path.getsize(target),
        "sha256": _sha256_file(target),
        "files": [entry["path"] for entry in manifest["files"]] + ["manifest.json"],
        "removed": removed,
        "kept": len(candidates) - len(removed),
        "generated_at": manifest["generated_at"],
    }


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(
        description="Back up muse2api data/accounts.json, data/tasks.json and the profile root.")
    parser.add_argument("--home", default=os.environ.get("MUSE2API_HOME") or os.getcwd(),
                        help="muse2api home dir (default: $MUSE2API_HOME or cwd)")
    parser.add_argument("--profile-root", default=os.environ.get("MUSE2API_PROFILE_ROOT") or None,
                        help="browser profile root to include when it exists "
                             "(default: $MUSE2API_PROFILE_ROOT, may be omitted)")
    parser.add_argument("--out", default=None,
                        help="output directory (default: <home>/backups)")
    parser.add_argument("--keep", type=int, default=7,
                        help="how many backups to keep, newest first (default: 7, min 1)")
    args = parser.parse_args(argv)
    try:
        summary = create_backup(args.home, args.profile_root, args.out, args.keep)
    except Exception as exc:  # noqa: BLE001 - CLI boundary: message + exit 1
        print(f"backup failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=True, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
