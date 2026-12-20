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


def copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst, follow_symlinks=False)


def copy_tree(src: Path, dst: Path, excludes: list) -> None:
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
                copy_tree(src, dst, item.get("exclude", []))
            elif kind == "sqlite":
                sqlite_backup(src, dst)
            else:
                raise ValueError(f"unsupported item type: {kind}")
        except Exception as exc:  # noqa: BLE001 - report the item that failed
            raise RuntimeError(f"staging item {item['id']} failed: {exc}") from exc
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

    tags = ["wb-backup", f"tier:{tier}"]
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


def cmd_restore(args: argparse.Namespace, manifest: dict) -> int:
    env, restic = build_env(manifest)
    target = Path(args.target).resolve()
    if target.exists() and any(target.iterdir()):
        raise RuntimeError(f"restore target is not empty: {target}")
    tmp = Path(tempfile.mkdtemp(prefix="wb-restore-"))
    try:
        run_restic(restic, env, ["restore", args.snapshot, "--target", str(tmp)])
        candidates = list(tmp.glob("**/workspace/backup/staging/current"))
        if not candidates:
            raise RuntimeError("restored snapshot does not contain the expected staging tree")
        source = candidates[0]
        target.mkdir(parents=True, exist_ok=True)
        for child in source.iterdir():
            if child.name == "_wb-backup":
                continue
            destination = target / child.name
            if destination.exists():
                raise RuntimeError(f"refusing to overwrite existing path: {destination}")
            if child.is_dir() and not child.is_symlink():
                shutil.copytree(child, destination, symlinks=True, copy_function=shutil.copy2)
            elif child.is_symlink():
                os.symlink(os.readlink(child), destination)
            else:
                shutil.copy2(child, destination, follow_symlinks=False)
        log(f"restored {args.snapshot} into {target}")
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
    p_restore = sub.add_parser("restore", help="restore a snapshot into an empty directory")
    p_restore.add_argument("--snapshot", default="latest")
    p_restore.add_argument("--target", required=True, help="destination directory for restored /workspace tree")

    args = parser.parse_args(argv)
    manifest = load_manifest(Path(args.manifest))
    handlers = {
        "init": cmd_init,
        "backup": cmd_backup,
        "snapshots": cmd_snapshots,
        "restore": cmd_restore,
    }
    try:
        return handlers[args.command](args, manifest)
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"[wb-backup] ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
