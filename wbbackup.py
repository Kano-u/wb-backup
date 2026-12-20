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
import posixpath
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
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


def openlist_settings(manifest: dict):
    cfg = manifest.get("openlist") or {}
    if not cfg.get("enabled"):
        return None
    token_key = cfg.get("token_key", "OPENLIST_ADMIN_TOKEN")
    token = load_env_file(Path(cfg["token_env_file"])).get(token_key) or os.environ.get(token_key)
    if not token:
        raise RuntimeError(f"openlist token {token_key} is not set in {cfg['token_env_file']}")
    base = cfg["base_url"].rstrip("/")
    remote_path = (cfg.get("remote_path") or "/").rstrip("/") or "/"
    subdir = (cfg.get("mirror_subdir") or "").strip("/")
    remote_root = remote_path + ("/" + subdir if subdir else "")
    return {
        "base": base,
        "token": token,
        "remote_root": remote_root,
        "remote_path": remote_path,
        "chunk_size": max(1, int(cfg.get("chunk_size_mb", 10))) * 1024 * 1024,
        "timeout": float(cfg.get("timeout_seconds", 1800)),
    }


def openlist_request(cfg: dict, method: str, path: str, data=None, headers=None, timeout=120):
    url = cfg["base"] + path
    req_headers = {"Authorization": cfg["token"]}
    if headers:
        req_headers.update(headers)
    if data is not None and not isinstance(data, (bytes, bytearray)):
        data = json.dumps(data).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            try:
                return resp.status, json.loads(raw.decode("utf-8")) if raw else None
            except json.JSONDecodeError:
                return resp.status, raw.decode("utf-8", "replace")[:300]
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw.decode("utf-8")) if raw else None
        except json.JSONDecodeError:
            return exc.code, raw.decode("utf-8", "replace")[:300]
    except Exception as exc:  # noqa: BLE001 - returned to retry/error paths
        return None, str(exc)


def openlist_list(cfg: dict, path: str):
    items = []
    page = 1
    while True:
        status, body = openlist_request(
            cfg,
            "POST",
            "/api/fs/list",
            {"path": path, "page": page, "per_page": 200, "refresh": True},
            timeout=60,
        )
        if not isinstance(body, dict) or body.get("code") != 200:
            if page == 1:
                return None
            raise RuntimeError(f"openlist list failed for {path} page {page}: status={status} body={body}")
        data = body.get("data") or {}
        content = data.get("content") or []
        items.extend(content)
        total = int(data.get("total") or len(items))
        if len(items) >= total or not content:
            break
        page += 1
    return items


def openlist_mkdir(cfg: dict, path: str) -> None:
    status, body = openlist_request(cfg, "POST", "/api/fs/mkdir", {"path": path}, timeout=60)
    if isinstance(body, dict) and body.get("code") == 200:
        return
    if openlist_list(cfg, path) is not None:
        return
    raise RuntimeError(f"openlist mkdir failed for {path}: status={status} body={body}")


def openlist_scan(cfg: dict):
    files = {}
    dirs = set()

    def walk(path: str, rel: str) -> bool:
        entries = openlist_list(cfg, path)
        if entries is None:
            return False
        dirs.add(rel)
        for entry in entries:
            name = entry.get("name")
            if not name:
                continue
            child_rel = f"{rel}/{name}" if rel else name
            if entry.get("is_dir"):
                walk(path.rstrip("/") + "/" + name, child_rel)
            else:
                files[child_rel] = int(entry.get("size") or 0)
        return True

    exists = walk(cfg["remote_root"], "")
    return files, dirs, exists


def local_repo_files(repo_path: Path) -> dict:
    if not repo_path.is_dir():
        raise RuntimeError(f"restic repository directory not found: {repo_path}")
    files = {}
    for path in repo_path.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(repo_path).as_posix()
        if rel == "locks" or rel.startswith("locks/"):
            continue
        files[rel] = path
    return files


def upload_priority(rel: str) -> int:
    if rel == "config":
        return 0
    if rel.startswith("keys/"):
        return 1
    if rel.startswith("data/"):
        return 2
    if rel.startswith("index/"):
        return 3
    if rel.startswith("snapshots/"):
        return 4
    return 5


def openlist_upload_stream(cfg: dict, local_path: Path, remote_path: str) -> None:
    headers = {
        "File-Path": urllib.parse.quote(remote_path, safe=""),
        "Content-Type": "application/octet-stream",
        "Overwrite": "true",
        "As-Task": "false",
    }
    data = local_path.read_bytes()
    status, body = openlist_request(
        cfg, "PUT", "/api/fs/put", data, headers, timeout=max(120, cfg["timeout"])
    )
    if status != 200 or not isinstance(body, dict) or body.get("code") != 200:
        raise RuntimeError(f"openlist stream upload failed for {remote_path}: status={status} body={body}")


def openlist_multipart_status(cfg: dict, upload_id: str):
    status, body = openlist_request(
        cfg,
        "GET",
        "/api/fs/multipart/status?upload_id=" + urllib.parse.quote(upload_id),
        None,
        {},
        timeout=60,
    )
    return status, body


def openlist_upload_multipart(cfg: dict, local_path: Path, remote_path: str) -> None:
    size = local_path.stat().st_size
    init_headers = {
        "File-Path": urllib.parse.quote(remote_path, safe=""),
        "X-File-Size": str(size),
        "X-Chunk-Size": str(cfg["chunk_size"]),
        "Content-Type": "application/octet-stream",
        "Last-Modified": str(int(local_path.stat().st_mtime * 1000)),
        "Overwrite": "true",
    }
    status, body = openlist_request(
        cfg, "POST", "/api/fs/multipart/init", None, init_headers, timeout=120
    )
    if not isinstance(body, dict) or body.get("code") != 200:
        raise RuntimeError(f"openlist multipart init failed for {remote_path}: status={status} body={body}")
    data = body.get("data") or {}
    upload_id = data.get("upload_id")
    if not upload_id:
        raise RuntimeError(f"openlist multipart init returned no upload_id for {remote_path}: {body}")
    if data.get("state") == "completed":
        return
    chunk_size = int(data.get("chunk_size") or cfg["chunk_size"])
    total_chunks = int(data.get("total_chunks") or ((size + chunk_size - 1) // chunk_size))
    received = set()
    for item in data.get("received") or []:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            for index in range(int(item[0]), int(item[1]) + 1):
                received.add(index)

    with local_path.open("rb") as fh:
        for index in range(total_chunks):
            if index in received:
                continue
            fh.seek(index * chunk_size)
            chunk = fh.read(min(chunk_size, size - index * chunk_size))
            attempts = 0
            while True:
                status, body = openlist_request(
                    cfg,
                    "PUT",
                    "/api/fs/multipart/chunk",
                    chunk,
                    {
                        "X-Upload-Id": upload_id,
                        "X-Chunk-Index": str(index),
                        "Content-Type": "application/octet-stream",
                    },
                    timeout=max(120, cfg["timeout"]),
                )
                code = body.get("code") if isinstance(body, dict) else None
                if status == 200 and code == 200:
                    state = (body.get("data") or {}).get("state") if isinstance(body.get("data"), dict) else None
                    if state == "completed":
                        return
                    break
                if code in (409, 429) or status in (409, 429) or status is None:
                    attempts += 1
                    if attempts > 60:
                        raise RuntimeError(f"multipart chunk {index} stalled for {remote_path}: {body}")
                    _, status_body = openlist_multipart_status(cfg, upload_id)
                    if isinstance(status_body, dict):
                        if status_body.get("code") == 404:
                            return
                        if status_body.get("code") == 200:
                            sdata = status_body.get("data") or {}
                            if sdata.get("state") == "completed":
                                return
                            if str(sdata.get("state", "")).startswith("failed"):
                                raise RuntimeError(
                                    f"multipart upload failed for {remote_path}: {sdata.get('error') or sdata.get('state')}"
                                )
                            present = set()
                            for item in sdata.get("received") or []:
                                if isinstance(item, (list, tuple)) and len(item) >= 2:
                                    for idx in range(int(item[0]), int(item[1]) + 1):
                                        present.add(idx)
                            if index in present:
                                break
                    time.sleep(min(1.0 * attempts, 5.0))
                    continue
                raise RuntimeError(
                    f"multipart chunk {index} failed for {remote_path}: status={status} body={body}"
                )

    status, body = openlist_request(
        cfg, "POST", "/api/fs/multipart/complete", None, {"X-Upload-Id": upload_id}, timeout=max(120, cfg["timeout"])
    )
    if isinstance(body, dict) and body.get("code") == 200:
        sdata = body.get("data") or {}
        if sdata.get("state") in (None, "", "completed"):
            return

    deadline = time.time() + cfg["timeout"]
    while time.time() < deadline:
        _, status_body = openlist_multipart_status(cfg, upload_id)
        if isinstance(status_body, dict):
            if status_body.get("code") == 404:
                return
            if status_body.get("code") == 200:
                sdata = status_body.get("data") or {}
                state = str(sdata.get("state", ""))
                if state == "completed":
                    return
                if state.startswith("failed"):
                    raise RuntimeError(
                        f"multipart upload failed for {remote_path}: {sdata.get('error') or state}"
                    )
        time.sleep(2)
    raise RuntimeError(f"multipart upload timed out for {remote_path}")


def sync_openlist_repo(manifest: dict, env: dict):
    cfg = openlist_settings(manifest)
    if not cfg:
        return None
    repo_path = Path(env["RESTIC_REPOSITORY"])
    local_files = local_repo_files(repo_path)
    openlist_mkdir(cfg, cfg["remote_path"])
    remote_files, remote_dirs, exists = openlist_scan(cfg)
    needed_dirs = set()
    for rel in local_files:
        parent = posixpath.dirname(rel)
        while parent:
            needed_dirs.add(parent)
            parent = posixpath.dirname(parent)
    if not exists:
        openlist_mkdir(cfg, cfg["remote_root"])
        remote_dirs.add("")
    for rel_dir in sorted(needed_dirs, key=lambda value: (value.count("/"), value)):
        if rel_dir in remote_dirs:
            continue
        openlist_mkdir(cfg, cfg["remote_root"] + "/" + rel_dir)
        remote_dirs.add(rel_dir)

    uploaded = []
    uploaded_bytes = 0
    skipped = 0
    for rel in sorted(local_files, key=lambda value: (upload_priority(value), value)):
        local_path = local_files[rel]
        size = local_path.stat().st_size
        if remote_files.get(rel) == size:
            skipped += 1
            continue
        remote_file = cfg["remote_root"] + "/" + rel
        if size > 1024 * 1024:
            openlist_upload_multipart(cfg, local_path, remote_file)
        else:
            openlist_upload_stream(cfg, local_path, remote_file)
        uploaded.append(rel)
        uploaded_bytes += size
        log(f"openlist upload {rel} ({size} bytes)")

    extra = sorted(set(remote_files) - set(local_files))
    deleted = 0
    if extra:
        groups = {}
        for rel in extra:
            parent = posixpath.dirname(rel)
            remote_dir = cfg["remote_root"] + ("/" + parent if parent else "")
            groups.setdefault(remote_dir, []).append(posixpath.basename(rel))
        for remote_dir, names in groups.items():
            status, body = openlist_request(
                cfg, "POST", "/api/fs/remove", {"dir": remote_dir, "names": names}, timeout=120
            )
            if not isinstance(body, dict) or body.get("code") != 200:
                raise RuntimeError(f"openlist remove failed in {remote_dir}: status={status} body={body}")
            deleted += len(names)
        log(f"openlist removed {deleted} obsolete file(s)")

    remote_files_after, _, exists_after = openlist_scan(cfg)
    if not exists_after:
        raise RuntimeError(f"openlist mirror missing after upload: {cfg['remote_root']}")
    bad = []
    for rel, local_path in local_files.items():
        if remote_files_after.get(rel) != local_path.stat().st_size:
            bad.append(rel)
    if bad:
        raise RuntimeError("openlist mirror incomplete: " + ", ".join(bad[:10]))
    summary = {
        "remote_root": cfg["remote_root"],
        "files": len(local_files),
        "uploaded": len(uploaded),
        "skipped": skipped,
        "deleted": len(extra),
        "bytes_uploaded": uploaded_bytes,
    }
    log(f"openlist mirror ok: {summary}")
    return summary


def verify_openlist_repo(manifest: dict, env: dict) -> None:
    cfg = openlist_settings(manifest)
    if not cfg:
        log("openlist disabled; skipping remote verification")
        return
    local_files = local_repo_files(Path(env["RESTIC_REPOSITORY"]))
    remote_files, _, exists = openlist_scan(cfg)
    if not exists:
        raise RuntimeError(f"openlist mirror not found: {cfg['remote_root']}")
    missing = [rel for rel, path in local_files.items() if remote_files.get(rel) != path.stat().st_size]
    extra = sorted(set(remote_files) - set(local_files))
    if missing or extra:
        raise RuntimeError(f"openlist mirror mismatch: missing_or_size={missing[:10]} extra={extra[:10]}")
    log(f"openlist mirror verify ok: {len(local_files)} files at {cfg['remote_root']}")


def openlist_upload_bytes(cfg: dict, data: bytes, remote_path: str, content_type: str) -> None:
    headers = {
        "File-Path": urllib.parse.quote(remote_path, safe=""),
        "Content-Type": content_type,
        "Overwrite": "true",
        "As-Task": "false",
    }
    status, body = openlist_request(cfg, "PUT", "/api/fs/put", data, headers, timeout=120)
    if status != 200 or not isinstance(body, dict) or body.get("code") != 200:
        raise RuntimeError(f"openlist doc upload failed for {remote_path}: status={status} body={body}")


def latest_snapshot_info(restic: Path, env: dict):
    result = subprocess.run(
        [str(restic), "snapshots", "--json", "--host", "wb-sandbox", "--tag", "wb-backup"],
        env=env,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"restic snapshots --json failed: {result.stderr.strip()}")
    snapshots = json.loads(result.stdout or "[]")
    if not snapshots:
        return None
    return sorted(snapshots, key=lambda item: item.get("time", ""))[-1]


def human_size(value: int) -> str:
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{value} B"


def upload_openlist_docs(manifest: dict, env: dict, restic: Path, meta: dict) -> None:
    cfg = openlist_settings(manifest)
    if not cfg:
        return
    items = meta.get("items", [])
    files_total = sum(int(item.get("files", 0)) for item in items)
    bytes_total = sum(int(item.get("bytes", 0)) for item in items)
    snapshot = latest_snapshot_info(restic, env) or {}
    snapshot_id = snapshot.get("short_id") or (snapshot.get("id") or "")[:8] or "unknown"
    snapshot_time = snapshot.get("time") or meta.get("created_at") or ""

    lines = [
        "wb-backup 云端镜像",
        "==================",
        f"仓库路径: {cfg['remote_root']}",
        f"最近快照: {snapshot_id}  ({snapshot_time})",
        f"逻辑内容: {files_total} 个文件, {bytes_total} 字节 ({human_size(bytes_total)})",
        "",
        "先看这里：",
        "- 真正的备份数据在 restic/ 目录，是 restic 加密仓库，不是明文文件。",
        "- 原始文件（如 /workspace/etc/wb.env）被打包加密进 restic/data/xx/<hash> 包文件，",
        "  不能直接在 OpenList 里打开；restic/index/ 和 restic/snapshots/ 负责索引与快照。",
        "- 体积小于逻辑内容是因为 restic 做了压缩和去重；数据没有缺失。",
        "",
        "备份项:",
    ]
    for item in items:
        restore_path = item.get("restore_path") or ("/workspace/" + item.get("dest", ""))
        lines.append(
            f"  - {restore_path}  ({item.get('files', 0)} files, {human_size(int(item.get('bytes', 0)))})"
        )
    lines += [
        "",
        "恢复方法（在沙箱或新环境）:",
        "  1. 从本目录下载 restic 整个目录到 /workspace/backup/restic",
        "  2. 使用 /workspace/etc/backup.env 里的 RESTIC_PASSWORD",
        "  3. restic check --read-data && restic restore latest --target <目录>",
        "  4. 或使用 wbbackup.py restore --snapshot latest --target <根前缀> 走清单映射恢复",
        "",
        "本文件、latest.json、latest-files.txt 由 wb-backup 每次备份后自动更新。",
    ]
    readme = "\n".join(lines) + "\n"
    latest = {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "snapshot_id": snapshot_id,
        "snapshot_time": snapshot_time,
        "logical_files": files_total,
        "logical_bytes": bytes_total,
        "logical_size": human_size(bytes_total),
        "repository_path": cfg["remote_root"],
        "items": items,
    }
    openlist_mkdir(cfg, cfg["remote_path"])
    openlist_upload_bytes(cfg, readme.encode("utf-8"), cfg["remote_path"] + "/README.md", "text/markdown; charset=utf-8")
    openlist_upload_bytes(
        cfg,
        (json.dumps(latest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        cfg["remote_path"] + "/latest.json",
        "application/json; charset=utf-8",
    )
    openlist_upload_bytes(
        cfg, readme.encode("utf-8"), cfg["remote_path"] + "/latest-files.txt", "text/plain; charset=utf-8"
    )
    log("openlist docs updated: README.md, latest.json, latest-files.txt")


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
    meta = json.loads((staging / "_wb-backup" / "metadata.json").read_text(encoding="utf-8"))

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
    latest_meta = Path("/workspace/backup/latest-metadata.json")
    latest_meta.parent.mkdir(parents=True, exist_ok=True)
    latest_meta.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if not args.no_upload:
        sync_openlist_repo(manifest, env)
        upload_openlist_docs(manifest, env, restic, meta)
    shutil.rmtree(staging, ignore_errors=True)
    log(f"backup finished: tier={tier}, items={len(staged)}, skipped={len(skipped)}")
    return 0


def cmd_upload(args: argparse.Namespace, manifest: dict) -> int:
    env, restic = build_env(manifest)
    sync_openlist_repo(manifest, env)
    meta_path = Path("/workspace/backup/latest-metadata.json")
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {"items": []}
    upload_openlist_docs(manifest, env, restic, meta)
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
        if args.remote:
            verify_openlist_repo(manifest, env)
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
    p_backup.add_argument("--no-upload", action="store_true", help="skip OpenList mirror upload")
    sub.add_parser("upload", help="sync the restic repository to OpenList")
    sub.add_parser("snapshots", help="list wb-backup snapshots")
    p_restore = sub.add_parser("restore", help="restore a snapshot into an empty root prefix")
    p_restore.add_argument("--snapshot", default="latest")
    p_restore.add_argument("--target", required=True, help="root prefix; workspace restores to TARGET/workspace/...")
    p_verify = sub.add_parser("verify", help="restore to a temp root and verify every manifest item")
    p_verify.add_argument("--snapshot", default="latest")
    p_verify.add_argument("--read-data", action="store_true", help="run restic check --read-data")
    p_verify.add_argument("--remote", action="store_true", help="also verify the OpenList repo mirror")

    args = parser.parse_args(argv)
    manifest = load_manifest(Path(args.manifest))
    handlers = {
        "init": cmd_init,
        "backup": cmd_backup,
        "upload": cmd_upload,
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
