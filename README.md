# wb-backup

WorkBuddy 沙箱的数据备份：**restic 作为备份引擎**，本目录只放清单和很薄的调度/暂存脚本，不单独开发备份软件。

- `manifest.json`：备份范围、分层、仓库路径、保留策略
- `wbbackup.py`：按清单生成一致性暂存目录，调用 restic 备份，支持恢复
- `scheduler.py` / `start.sh`：每天 03:30（Asia/Shanghai）运行 `easy` 层备份，错过时补跑

## 设计

- 备份在沙箱内执行，restic 仓库先放在 `/workspace/backup/restic`；
- 配置与数据库用单独的 `easy` 层，先备份小而有状态的数据；
- SQLite 数据库用 Python `sqlite3.Connection.backup()` 生成一致副本；
- 实际文件路径来自 `/workspace/backup/staging/current`，快照内保留原 `/workspace` 相对结构；
- 后续由调度器在每天 03:30（Asia/Shanghai）执行 `backup --tier easy`；
- 后续 OpenList 上传作为独立步骤，不影响本地 restic 快照。

## 部署到沙箱

```bash
# 在沙箱上
apt-get install -y restic
mkdir -p /workspace/wb-backup
tar -C /workspace/wb-backup -xzf /tmp/wb-backup.tgz
chmod +x /workspace/wb-backup/wbbackup.py

# 初始化仓库（密码与仓库路径在 /workspace/etc/backup.env）
python3 /workspace/wb-backup/wbbackup.py init
python3 /workspace/wb-backup/wbbackup.py backup --tier easy

# 启动每日 03:30 调度（boot.sh 会在重启后自动重新拉起）
bash /workspace/wb-backup/start.sh
```

## 清单说明

- `type`: `file` 普通文件、`dir` 目录、`sqlite` 在线 SQLite 备份
- `tier`: `easy` 先启用；`large`（桌面 home/apps）后续启用
- `dest`: 相对 `/workspace` 的恢复路径
- 不备份：二进制、venv、node_modules、构建产物、日志缓存；这些应能重新安装或构建
