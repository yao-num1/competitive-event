# -*- coding: utf-8 -*-
"""
数据维护：清理过期分享、软删帖子、旧任务事件；默认只统计，加 --apply 才真删。

用法：
    python server/maintenance.py             # 预览要清理多少
    python server/maintenance.py --apply     # 执行
    python server/maintenance.py --apply --vacuum

建议顺序：先 backup_db.py，再 --apply；cron 每周一次即可。

保留策略（可用参数改）：
  - 已过期分享：立即清理（链接本来就 404）；
  - 软删帖子：保留 30 天；
  - 任务事件：保留 90 天（指标看 7 天，留 90 天足够回看）。
"""

from __future__ import annotations

import argparse
import os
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

import database as db  # noqa: E402


def purge_expired_shares(conn) -> int:
    cur = conn.execute(
        "DELETE FROM shared_plans WHERE expires_at IS NOT NULL AND expires_at < datetime('now')"
    )
    return cur.rowcount


def purge_deleted_posts(conn, days: int = 30) -> int:
    cur = conn.execute(
        "DELETE FROM community_posts WHERE status = 'deleted' "
        "AND updated_at < datetime('now', ?)", (f"-{max(1, int(days))} days",)
    )
    return cur.rowcount


def purge_old_task_events(conn, days: int = 90) -> int:
    cur = conn.execute(
        "DELETE FROM task_events WHERE created_at < datetime('now', ?)",
        (f"-{max(1, int(days))} days",)
    )
    return cur.rowcount


def run(apply: bool = False, vacuum: bool = False,
        post_days: int = 30, task_days: int = 90) -> dict:
    conn = db.get_connection()
    try:
        stats = {
            "expired_shares": _count_or_delete(conn, "shared_plans",
                                              "expires_at IS NOT NULL AND expires_at < datetime('now')",
                                              apply),
            "deleted_posts": _count_or_delete(conn, "community_posts",
                                              "status = 'deleted' AND updated_at < datetime('now', ?)",
                                              apply, (f"-{max(1, post_days)} days",)),
            "old_task_events": _count_or_delete(conn, "task_events",
                                                "created_at < datetime('now', ?)",
                                                apply, (f"-{max(1, task_days)} days",)),
        }
        if apply:
            conn.commit()
            # 逐条函数保留给单测/脚本调用；这里用同一事务完成
            # （上面的 _count_or_delete 在 apply=True 时已执行 DELETE）
        if apply and vacuum:
            conn.execute("VACUUM")
        return stats
    finally:
        conn.close()


def _count_or_delete(conn, table: str, where: str, apply: bool, params=()) -> int:
    sql = f"SELECT COUNT(*) FROM {table} WHERE {where}"
    n = int(conn.execute(sql, params).fetchone()[0])
    if apply and n:
        conn.execute(f"DELETE FROM {table} WHERE {where}", params)
    return n


def main():
    parser = argparse.ArgumentParser(description="SmartTourism 数据维护")
    parser.add_argument("--apply", action="store_true", help="真正执行删除（默认只预览）")
    parser.add_argument("--vacuum", action="store_true", help="执行后 VACUUM（会短暂锁库）")
    parser.add_argument("--post-days", type=int, default=30, help="软删帖子保留天数")
    parser.add_argument("--task-days", type=int, default=90, help="任务事件保留天数")
    args = parser.parse_args()

    stats = run(apply=args.apply, vacuum=args.vacuum,
                post_days=args.post_days, task_days=args.task_days)
    mode = "已执行" if args.apply else "预览（未删除）"
    print(f"[{mode}] 过期分享 {stats['expired_shares']} 条 · "
          f"软删帖子 {stats['deleted_posts']} 条 · 旧任务事件 {stats['old_task_events']} 条")
    if not args.apply:
        print("      加 --apply 才会真的删除；建议先跑 backup_db.py。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
