# -*- coding: utf-8 -*-
"""
SQLite 在线备份：不锁库、可定时跑、备份后做完整性校验。

用法：
    python server/backup_db.py                 # 备份到 backups/，保留 7 份
    python server/backup_db.py --keep 14
    python server/backup_db.py --dir D:\\backups

建议 cron：
    0 3 * * * cd /opt/smarttourism && /opt/smarttourism/venv/bin/python server/backup_db.py --keep 14

说明：
  - 用 sqlite3 的 backup API（在线备份），WAL 模式下也能拿到一致快照；
  - 备份完执行 PRAGMA integrity_check，不通过就删掉并返回非 0；
  - 只保留最近 N 份，按文件修改时间清理。
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import datetime

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
for p in (_HERE, _ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)


def create_backup(db_path: str, out_dir: str, keep: int = 7) -> str:
    """创建一份一致性备份并校验；返回备份文件路径。"""
    if not os.path.exists(db_path):
        raise FileNotFoundError(f"数据库不存在: {db_path}")
    os.makedirs(out_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dst = os.path.join(out_dir, f"smarttourism_{stamp}.db")
    # 同秒重复执行时避免覆盖
    n = 1
    while os.path.exists(dst):
        dst = os.path.join(out_dir, f"smarttourism_{stamp}_{n}.db")
        n += 1

    src_conn = sqlite3.connect(db_path)
    dst_conn = sqlite3.connect(dst)
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
        row = dst_conn.execute("PRAGMA integrity_check").fetchone()
        ok = bool(row and row[0] == "ok")
    finally:
        dst_conn.close()
        src_conn.close()

    if not ok:
        try:
            os.remove(dst)
        except OSError:
            pass
        raise RuntimeError("备份完整性校验失败，已删除该备份")

    _prune(out_dir, keep)
    return dst


def _prune(out_dir: str, keep: int) -> None:
    keep = max(1, int(keep or 1))
    files = [
        os.path.join(out_dir, f) for f in os.listdir(out_dir)
        if f.startswith("smarttourism_") and f.endswith(".db")
    ]
    files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    for old in files[keep:]:
        try:
            os.remove(old)
        except OSError:
            pass


def main():
    parser = argparse.ArgumentParser(description="SmartTourism SQLite 在线备份")
    parser.add_argument("--dir", default=os.path.join(_ROOT, "backups"), help="备份目录")
    parser.add_argument("--keep", type=int, default=7, help="保留最近 N 份（默认 7）")
    parser.add_argument("--db", default="", help="数据库路径（默认取 SMARTTOURISM_DB 或 data/smarttourism.db）")
    args = parser.parse_args()

    db_path = args.db or os.getenv("SMARTTOURISM_DB") or os.path.join(_ROOT, "data", "smarttourism.db")
    try:
        path = create_backup(db_path, args.dir, args.keep)
    except Exception as e:  # noqa: BLE001
        print(f"[FAIL] 备份失败: {e}")
        return 1
    size = os.path.getsize(path)
    print(f"[OK] 备份完成: {path} ({size / 1024:.1f} KB)")
    print(f"     保留最近 {max(1, args.keep)} 份于 {args.dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
