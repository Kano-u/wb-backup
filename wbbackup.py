#!/usr/bin/env python3
"""wb-backup: manifest-driven restic wrapper for the WorkBuddy sandbox.

It stages a consistent copy of the declared state under the configured
staging directory, hands it to restic, and applies the retention policy.
Only the Python standard library and the restic binary are required.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_MANIFEST = HERE / "manifest.json"


def log(message: str) -> None:
    print(f"[wb-backup] {message}", flush=True)


def load_manifest(path: Path) -> dict:
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def load_env_file(path: Path) -> dict:
    values = {}
    if not path.exists():
        return values
    with path.open(encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def is_excluded(rel: str, name: str, patterns: list) -> bool:
    for pattern in patterns or []:
        if "/" in pattern:
            if fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(rel, pattern + "/*"):
                return True
        elif fnmatch.fnmatch(name, pattern):
            return True
    return False


def is_sqlite_file(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


def default_restore_path(item: dict) -> str:
    return item.get("restore_path") or "/workspace/" + item["dest"]


def tree_stats(path: Path) -> dict:
    files = 0
    byte_count = 0
    links = 0
    if path.is_symlink():
        return {"files": 0, "bytes": 0, "links": 1}
    if path.is_file():
        return {"files": 1, "bytes": path.stat().st_size, "links": 0}
    for root, dirs, names in os.walk(path, followlinks=False):
        root_path = Path(root)
        for name in list(dirs) + list(names):
            entry = root_path / name
            if entry.is_symlink():
                links += 1
        for name in names:
            entry = root_path / name
            if not entry.is_symlink() and entry.is_file():
                files += 1
                byte_count += entry.stat().st_size
    return {"files": files, "bytes": byte_count, "links": links}


def copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst, follow_symlinks=False)


def copy_tree(src: Path, dst: Path, excludes: list, sqlite: bool = False) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for root, dirs, files in os.walk(src, followlinks=False):
        root_path = Path(root)
        rel_root = root_path.relative_to(src)
        kept_dirs = []
        for name in dirs:
            rel = (rel_root / name).as_posix()
            if is_excluded(rel, name, excludes):
                continue
            src_dir = root_path / name
            dst_dir = dst / rel
            dst_dir.parent.mkdir(parents=True, exist_ok=True)
            if src_dir.is_symlink():
                if dst_dir.exists() or dst_dir.is_symlink():
                    dst_dir.unlink()
                os.symlink(os.readlink(src_dir), dst_dir)
                continue
            dst_dir.mkdir(parents=True, exist_ok=True)
            shutil.copystat(src_dir, dst_dir, follow_symlinks=False)
            kept_dirs.append(name)
        dirs[:] = kept_dirs
        for name in files:
            rel = (rel_root / name).as_posix()
            if is_excluded(rel, name, excludes):
                continue
            src_file = root_path / name
            dst_file = dst / rel
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            if src_file.is_symlink():
                if dst_file.exists() or dst_file.is_symlink():
                    dst_file.unlink()
                os.symlink(os.readlink(src_file), dst_file)
            elif src_file.is_file():
                if sqlite and is_sqlite_file(src_file):
                    try:
                        sqlite_backup(src_file, dst_file)
                        shutil.copystat(src_file, dst_file)
                        continue
                    except Exception as exc:  # noqa: BLE001 - fall back to a raw copy
                        log(f"warning: sqlite backup failed for {src_file}: {exc}; copying raw")
                shutil.copy2(src_file, dst_file)


def sqlite_backup(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    source = sqlite3.connect(str(src), timeout=30)
    try:
        target = sqlite3.connect(str(dst))
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()
    os.chmod(dst, 0o600)


def stage_tier(manifest: dict, tier: str) -> tuple[Path, list, list]:
    config = manifest["repository"]
    staging = Path(config["staging_dir"])
    if not staging.is_relative_to(Path("/workspace/backup")):
        raise RuntimeError(f"refusing staging dir outside /workspace/backup: {staging}")
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True, mode=0o700)

    staged = []
    skipped = []
    meta_items = []
    for item in manifest.get("items", []):
        if item.get("tier") != tier:
            continue
        src = Path(item["source"])
        dst = staging / item["dest"]
        if not src.exists() and not src.is_symlink():
            log(f"skip {item['id']}: missing {src}")
            skipped.append({"id": item["id"], "reason": "missing", "source": str(src)})
            continue
        kind = item.get("type", "file")
        try:
            if kind == "file":
                copy_file(src, dst)
            elif kind == "dir":
                copy_tree(src, dst, item.get("exclude", []), bool(item.get("sqlite", False)))
            elif kind == "sqlite":
                sqlite_backup(src, dst)
            else:
                raise ValueError(f"unsupported item type: {kind}")
        except Exception as exc:  # noqa: BLE001 - report the item that failed
            raise RuntimeError(f"staging item {item['id']} failed: {exc}") from exc
        stats = tree_stats(dst)
        meta_items.append(
            {
                "id": item["id"],
                "dest": item["dest"],
                "type": kind,
                "restore_path": default_restore_path(item),
                "files": stats["files"],
                "bytes": stats["bytes"],
                "links": stats["links"],
            }
        )
        staged.append(item["id"])

    meta_dir = staging / "_wb-backup"
    meta_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "schema": 1,
        "tier": tier,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "host": os.uname().nodename if hasattr(os, "uname") else "",
        "staged": staged,
        "skipped": skipped,
        "items": meta_items,
    }
    (meta_dir / "metadata.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    shutil.copy2(DEFAULT_MANIFEST, meta_dir / "manifest.json")
    log(f"staged {len(staged)} item(s), skipped {len(skipped)}")
    return staging, staged, skipped


def build_env(manifest: dict) -> tuple[dict, Path]:
    repo = manifest["repository"]
    env_file = Path(repo["env_file"])
    env = dict(os.environ)
    env.update(load_env_file(env_file))
    env.setdefault("RESTIC_REPOSITORY", repo["path"])
    env.setdefault("RESTIC_CACHE_DIR", repo.get("cache_dir", "/workspace/backup/restic-cache"))
    if not env.get("RESTIC_PASSWORD"):
        raise RuntimeError(f"RESTIC_PASSWORD is not set in {env_file}")
    restic = env.get("RESTIC_BIN") or shutil.which("restic")
    if not restic:
        raise RuntimeError("restic binary not found in PATH (set RESTIC_BIN or install restic)")
    return env, Path(restic)


def run_restic(restic: Path, env: dict, args: list, check: bool = True) -> int:
    cmd = [str(restic)] + args
    log("running: " + " ".join(cmd))
    result = subprocess.run(cmd, env=env)
    if check and result.returncode != 0:
        raise RuntimeError(f"restic failed with exit code {result.returncode}")
    return result.returncode


def restic_initialized(restic: Path, env: dict) -> bool:
    result = subprocess.run(
        [str(restic), "cat", "config"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def cmd_init(args: argparse.Namespace, manifest: dict) -> int:
    env, restic = build_env(manifest)
    if restic_initialized(restic, env):
        log("repository already initialized")
        return 0
    repo = Path(env["RESTIC_REPOSITORY"])
    if not env["RESTIC_REPOSITORY"].startswith(("s3:", "rest:", "sftp:", "rclone:", "b2:")):
        repo.mkdir(parents=True, exist_ok=True)
        os.chmod(repo, 0o700)
    return run_restic(restic, env, ["init"])


def cmd_backup(args: argparse.Namespace, manifest: dict) -> int:
    env, restic = build_env(manifest)
    if not restic_initialized(restic, env):
        raise RuntimeError("restic repository is not initialized; run `wbbackup.py init` first")
    tier = args.tier
    tiers = manifest.get("tiers", {})
    if tier not in tiers:
        raise RuntimeError(f"unknown tier: {tier}")
    if not tiers[tier].get("enabled", False):
        raise RuntimeError(f"tier is disabled in manifest: {tier}")

    staging, staged, skipped = stage_tier(manifest, tier)
    if not staged:
        raise RuntimeError("no items were staged")

    backup_args = [
        "backup",
        "--host",
        "wb-sandbox",
        "--tag",
        "wb-backup",
        "--tag",
        f"tier:{tier}",
        str(staging),
    ]
    run_restic(restic, env, backup_args)

    if not args.no_forget:
        retention = manifest.get("retention", {})
        forget_args = [
            "forget",
            "--host",
            "wb-sandbox",
            "--tag",
            "wb-backup",
            "--keep-daily",
            str(retention.get("daily", 7)),
            "--keep-weekly",
            str(retention.get("weekly", 4)),
            "--keep-monthly",
            str(retention.get("monthly", 3)),
        ]
        if not args.no_prune:
            forget_args.append("--prune")
        run_restic(restic, env, forget_args)

    run_restic(restic, env, ["snapshots", "--host", "wb-sandbox", "--tag", "wb-backup"])
    shutil.rmtree(staging, ignore_errors=True)
    log(f"backup finished: tier={tier}, items={len(staged)}, skipped={len(skipped)}")
    return 0


def cmd_snapshots(args: argparse.Namespace, manifest: dict) -> int:
    env, restic = build_env(manifest)
    return run_restic(restic, env, ["snapshots", "--host", "wb-sandbox", "--tag", "wb-backup"])


def restore_snapshot(manifest: dict, env: dict, restic: Path, snapshot: str, root_prefix: Path) -> tuple[dict, Path]:
    root = root_prefix.resolve()
    if root.exists() and any(root.iterdir()):
        raise RuntimeError(f"restore target is not empty: {root}")
    root.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="wb-restore-"))
    try:
        run_restic(restic, env, ["restore", snapshot, "--target", str(tmp)])
        candidates = list(tmp.glob("**/workspace/backup/staging/current"))
        if not candidates:
            raise RuntimeError("restored snapshot does not contain the expected staging tree")
        current = candidates[0]
        meta_path = current / "_wb-backup" / "metadata.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {"items": []}
        meta_by_id = {entry["id"]: entry for entry in meta.get("items", [])}
        restored = []
        for item in manifest.get("items", []):
            item_id = item["id"]
            if meta_by_id and item_id not in meta_by_id:
                continue
            staged = current / item["dest"]
            if not staged.exists() and not staged.is_symlink():
                if meta_by_id:
                    raise RuntimeError(f"snapshot is missing manifest item {item_id}: {staged}")
                continue
            destination = root / default_restore_path(item).lstrip("/")
            destination.parent.mkdir(parents=True, exist_ok=True)
            if staged.is_dir() and not staged.is_symlink():
                copy_tree(staged, destination, [])
            elif staged.is_symlink():
                if destination.exists() or destination.is_symlink():
                    destination.unlink()
                os.symlink(os.readlink(staged), destination)
            else:
                copy_file(staged, destination)
            restored.append(item_id)
        meta["restored"] = restored
        return meta, root
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def cmd_restore(args: argparse.Namespace, manifest: dict) -> int:
    env, restic = build_env(manifest)
    meta, root = restore_snapshot(manifest, env, restic, args.snapshot, Path(args.target))
    log(f"restored {args.snapshot} into {root} ({len(meta.get('restored', []))} items)")
    return 0


def cmd_verify(args: argparse.Namespace, manifest: dict) -> int:
    env, restic = build_env(manifest)
    tmp = Path(tempfile.mkdtemp(prefix="wb-verify-"))
    try:
        meta, root = restore_snapshot(manifest, env, restic, args.snapshot, tmp)
        check_args = ["check"]
        if args.read_data:
            check_args.append("--read-data")
        run_restic(restic, env, check_args)
        items_by_id = {item["id"]: item for item in manifest.get("items", [])}
        failures = []
        sqlite_checked = 0
        for meta_item in meta.get("items", []):
            item = items_by_id.get(meta_item["id"])
            if not item:
                failures.append(f"item {meta_item['id']} is no longer in manifest")
                continue
            actual = root / default_restore_path(item).lstrip("/")
            if not actual.exists() and not actual.is_symlink():
                failures.append(f"missing restored path for {item['id']}: {actual}")
                continue
            stats = tree_stats(actual)
            for key in ("files", "bytes", "links"):
                if stats[key] != meta_item.get(key, 0):
                    failures.append(
                        f"{item['id']} {key} mismatch: expected {meta_item.get(key, 0)}, got {stats[key]}"
                    )
            if item.get("type") == "sqlite" or item.get("sqlite"):
                candidates = [actual] if actual.is_file() else list(actual.rglob("*"))
                for candidate in candidates:
                    if candidate.is_symlink() or not candidate.is_file():
                        continue
                    if not is_sqlite_file(candidate):
                        continue
                    try:
                        conn = sqlite3.connect(f"file:{candidate}?mode=ro", uri=True)
                        try:
                            result = conn.execute("pragma integrity_check").fetchone()[0]
                        finally:
                            conn.close()
                    except Exception as exc:  # noqa: BLE001 - report corrupt/unreadable DBs
                        failures.append(f"sqlite open failed for {candidate}: {exc}")
                        continue
                    if result != "ok":
                        failures.append(f"sqlite integrity_check failed for {candidate}: {result}")
                    sqlite_checked += 1
        if failures:
            raise RuntimeError("verification failed:\n" + "\n".join(failures))
        log(
            f"verify ok: {len(meta.get('items', []))} items, {sqlite_checked} sqlite db(s), "
            f"snapshot={args.snapshot}"
        )
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="wb-backup restic wrapper")
    parser.add_argument("--manifest", default=str(DEFAULT_MANIFEST), help="manifest.json path")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="initialize the restic repository")
    p_backup = sub.add_parser("backup", help="stage and back up one tier")
    p_backup.add_argument("--tier", default="easy", help="tier to back up (default: easy)")
    p_backup.add_argument("--no-forget", action="store_true", help="skip retention/prune")
    p_backup.add_argument("--no-prune", action="store_true", help="forget but do not prune")
    sub.add_parser("snapshots", help="list wb-backup snapshots")
    p_restore = sub.add_parser("restore", help="restore a snapshot into an empty root prefix")
    p_restore.add_argument("--snapshot", default="latest")
    p_restore.add_argument("--target", required=True, help="root prefix; workspace restores to TARGET/workspace/...")
    p_verify = sub.add_parser("verify", help="restore to a temp root and verify every manifest item")
    p_verify.add_argument("--snapshot", default="latest")
    p_verify.add_argument("--read-data", action="store_true", help="run restic check --read-data")

    args = parser.parse_args(argv)
    manifest = load_manifest(Path(args.manifest))
    handlers = {
        "init": cmd_init,
        "backup": cmd_backup,
        "snapshots": cmd_snapshots,
        "restore": cmd_restore,
        "verify": cmd_verify,
    }
    try:
        return handlers[args.command](args, manifest)
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"[wb-backup] ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
