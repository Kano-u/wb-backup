# wb-backup

WorkBuddy 沙箱的数据备份：**restic 作为备份引擎**，本目录只放清单和很薄的调度/暂存脚本，不单独开发备份软件。

- `manifest.json`：备份范围、分层、仓库路径、保留策略
- `wbbackup.py`：按清单生成一致性暂存目录，调用 restic 备份，支持恢复与校验
- `scheduler.py` / `start.sh`：每天 03:30（Asia/Shanghai）运行 `easy` 层备份，错过时补跑
- `openlist`：备份后把加密的 restic 仓库镜像到 OpenList `/移动云/wb-backup/restic`（使用 OpenList 原生 API 分片上传，不是 WebDAV）

## 设计

- 备份在沙箱内执行，restic 仓库先放在 `/workspace/backup/restic`；
- 当前 `easy` 层包含配置、数据库、应用状态和用户数据；
- SQLite 数据库用 Python `sqlite3.Connection.backup()` 生成一致副本；
- 桌面备份包含用户文件与 XFCE/Fcitx5 配置，但排除浏览器 profile 与缓存（`.config/cloud-browser`、`.config/google-chrome`、`.cache` 等）；
- 实际文件路径来自 `/workspace/backup/staging/current`，快照内保留原 `/workspace` 相对结构；
- `restore` 的 `--target` 是一个根前缀：`/workspace` 下内容恢复到 `TARGET/workspace/...`，`/root/.dsh` 恢复到 `TARGET/root/.dsh`；
- `verify` 会把最新快照恢复到临时目录，逐项核对文件数/字节数并检查 SQLite 完整性；加 `--remote` 还会核对 OpenList 仓库镜像的文件列表和大小；
- 不备份二进制、venv、node_modules、构建产物、日志缓存；这些应能重新安装或构建（RustDesk 服务端只备份 `data/` 下的密钥与数据库，不备份 `hbbs`/`hbbr` 和构建目录；Apollo 中转只随 `etc` 与 `workbuddy-exec` 备份配置和脚本，不备份 wstunnel 二进制与日志）；
- OpenList 上传作为备份后的同步步骤：镜像的是已加密的 restic 仓库（`/移动云/wb-backup/restic`），使用 `/api/fs/multipart/*` 分片上传并支持断点续传/重试，删除本地 prune 掉的远端旧文件；
- OpenList 的 WebDAV 使用用户名/密码 Basic 认证，而原生 API 直接复用 `/workspace/etc/wb.env` 中的 `OPENLIST_ADMIN_TOKEN`，并支持分片断点续传，所以使用 API 而不是 WebDAV。

## 部署到沙箱

```bash
# 在沙箱上
apt-get install -y restic
mkdir -p /workspace/wb-backup
tar -C /workspace/wb-backup -xzf /tmp/wb-backup.tgz
chmod +x /workspace/wb-backup/wbbackup.py /workspace/wb-backup/scheduler.py /workspace/wb-backup/start.sh

# 初始化仓库（密码与仓库路径在 /workspace/etc/backup.env）
python3 /workspace/wb-backup/wbbackup.py init
python3 /workspace/wb-backup/wbbackup.py backup --tier easy
python3 /workspace/wb-backup/wbbackup.py upload
python3 /workspace/wb-backup/wbbackup.py verify --snapshot latest --read-data --remote

# 启动每日 03:30 调度（boot.sh 会在重启后自动重新拉起）
bash /workspace/wb-backup/start.sh
```

## 清单说明

- `type`: `file` 普通文件、`dir` 目录、`sqlite` 显式 SQLite 在线备份；`dir` 可设 `sqlite: true` 自动识别并在线备份其中的 SQLite 文件
- `tier`: 当前全部启用项都在 `easy` 层
- `dest`: 相对 staging 根的路径，同时决定默认恢复路径 `/workspace/<dest>`
- `restore_path`: 可选，绝对恢复路径（如 `/root/.dsh`）
- `exclude`: 排除的目录/文件名（如 `node_modules`、`.git`）
