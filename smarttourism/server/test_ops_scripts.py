# -*- coding: utf-8 -*-
"""
运营脚本测试：备份能校验、维护只删该删的。

覆盖：
  1. maintenance 预览只统计、不删除；
  2. --apply 删除过期分享/软删帖子/旧任务事件，保留最近任务事件；
  3. backup_db 生成可打开的备份，integrity_check=ok；
  4. keep=1 时旧备份被清理。

用 data/ 下的临时库，不碰主库。

运行：  python server/test_ops_scripts.py
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys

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

_TEST_DB = os.path.join(_ROOT, "data", "_test_ops.db")
_BACKUP_DIR = os.path.join(_ROOT, "data", "_test_ops_backups")
os.environ["SMARTTOURISM_DB"] = _TEST_DB
os.environ.setdefault("SMARTTOURISM_MEMORY", "0")
os.environ.setdefault("SMARTTOURISM_LLM_CACHE", "0")

import database as db  # noqa: E402
import backup_db  # noqa: E402
import maintenance  # noqa: E402

_PASS = 0
_FAIL = 0


def check(name, cond, extra=""):
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  [PASS] {name}")
    else:
        _FAIL += 1
        print(f"  [FAIL] {name}" + (f"  ({extra})" if extra else ""))


def main():
    print("=" * 56)
    print("运营脚本测试")
    print("=" * 56)
    if os.path.exists(_TEST_DB):
        os.remove(_TEST_DB)
    shutil.rmtree(_BACKUP_DIR, ignore_errors=True)
    db.init_db()

    # 造数据：1 条过期分享 / 1 条软删帖子 / 1 条旧任务 + 1 条新任务
    db.create_shared_plan("expiredtoken", "u1", "过期", "杭州", 2, "正文" * 20, ttl_days=30)
    conn = db.get_connection()
    conn.execute("UPDATE shared_plans SET expires_at = '2000-01-01 00:00:00' WHERE token = 'expiredtoken'")
    conn.commit()
    conn.close()

    p = db.create_community_post("cp_ops_test", "u1", "游客", "旧帖", "这是一条会被清理的软删帖子内容", "测试", "route")
    db.delete_community_post(p["id"], "u1")
    conn = db.get_connection()
    conn.execute("UPDATE community_posts SET updated_at = datetime('now','-40 days') WHERE id = ?", (p["id"],))
    conn.commit()
    conn.close()

    db.save_task_event("u1", "plan", "done", duration_ms=1000)
    conn = db.get_connection()
    conn.execute("UPDATE task_events SET created_at = '2000-01-01 00:00:00' WHERE task_type='plan'")
    conn.commit()
    conn.close()
    db.save_task_event("u1", "plan", "done", duration_ms=1000)  # 最近一条，应保留

    # 1) 预览不删
    stats = maintenance.run(apply=False)
    check("预览统计过期分享=1", stats["expired_shares"] == 1, stats)
    check("预览统计软删帖子=1", stats["deleted_posts"] == 1, stats)
    check("预览统计旧任务=1", stats["old_task_events"] == 1, stats)
    conn = db.get_connection()
    n_share = conn.execute("SELECT COUNT(*) FROM shared_plans").fetchone()[0]
    conn.close()
    check("预览后分享仍在", n_share == 1, n_share)

    # 2) 执行删除
    stats = maintenance.run(apply=True)
    check("执行删除计数", stats == {"expired_shares": 1, "deleted_posts": 1, "old_task_events": 1}, stats)
    conn = db.get_connection()
    n_share = conn.execute("SELECT COUNT(*) FROM shared_plans").fetchone()[0]
    n_post = conn.execute("SELECT COUNT(*) FROM community_posts").fetchone()[0]
    n_task = conn.execute("SELECT COUNT(*) FROM task_events").fetchone()[0]
    conn.close()
    check("过期分享已删", n_share == 0, n_share)
    check("软删帖子已删", n_post == 0, n_post)
    check("只删旧任务、保留新任务", n_task == 1, n_task)

    # 3) 备份 + 校验
    b1 = backup_db.create_backup(_TEST_DB, _BACKUP_DIR, keep=2)
    check("备份文件存在", os.path.exists(b1), b1)
    conn = sqlite3.connect(b1)
    ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
    conn.close()
    check("备份 integrity_check=ok", ok == "ok", ok)
    b2 = backup_db.create_backup(_TEST_DB, _BACKUP_DIR, keep=1)
    files = [f for f in os.listdir(_BACKUP_DIR) if f.endswith(".db")]
    check("keep=1 只留一份", len(files) == 1, files)
    check("保留的是新备份", os.path.basename(b2) in files, files)

    # 清理
    for suffix in ("", "-wal", "-shm"):
        try:
            pth = _TEST_DB + suffix
            if os.path.exists(pth):
                os.remove(pth)
        except OSError:
            pass
    shutil.rmtree(_BACKUP_DIR, ignore_errors=True)

    print(f"\n{'=' * 56}\n运营脚本: {_PASS} passed / {_FAIL} failed\n{'=' * 56}")
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
