# -*- coding: utf-8 -*-
"""
任务看板（命令行版）：给答辩/复盘报「任务完成率」，不是接口调用量。

用法：
    python server/report_tasks.py            # 最近 7 天
    python server/report_tasks.py 30         # 最近 30 天

口径：
    accepted        用户点了任务入口（对话 Action 卡 / 生成按钮）
    done            任务生成成功
    saved           结果被保存成资产（如保存行程）
    completion_rate done / accepted
    save_rate       saved / done
    success_rate    (done + saved) / (done + saved + failed)

没有数据就打印“暂无任务数据”，不拿假数凑。
"""

from __future__ import annotations

import os
import sys

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import database as db  # noqa: E402


def _fmt(v):
    return "-" if v is None else f"{v}"


def main():
    days = 7
    if len(sys.argv) > 1:
        try:
            days = max(1, min(int(sys.argv[1]), 90))
        except ValueError:
            print("天数需为整数，例如：python server/report_tasks.py 14")
            return 2

    db.init_db()
    stats = db.get_task_stats(days)
    funnel = stats.get("funnel") or {}
    print("=" * 78)
    print(f"任务看板（最近 {days} 天） · 事件总数 {stats.get('total_events', 0)}")
    print("=" * 78)
    if not funnel:
        print("暂无任务数据：先在页面点一次 Action 卡 / 生成 / 保存，再回来跑这个脚本。")
        return 0

    header = f"{'任务':<12}{'accepted':>10}{'started':>8}{'done':>8}{'saved':>8}{'failed':>8}{'完成率':>10}{'保存率':>10}{'成功率':>10}{'均耗时':>10}"
    print(header)
    print("-" * len(header))
    for task, s in sorted(funnel.items()):
        avg = (stats.get("avg_duration_ms") or {}).get(task)
        avg_s = f"{round((avg or 0) / 1000, 1)}s" if avg else "-"
        completion = _fmt(s.get("completion_rate")) + ("%" if s.get("completion_rate") is not None else "")
        save_rate = _fmt(s.get("save_rate")) + ("%" if s.get("save_rate") is not None else "")
        success = _fmt(s.get("success_rate")) + ("%" if s.get("success_rate") is not None else "")
        print(f"{task:<12}{s.get('accepted', 0):>10}{s.get('started', 0):>8}{s.get('done', 0):>8}"
              f"{s.get('saved', 0):>8}{s.get('failed', 0):>8}{completion:>10}{save_rate:>10}{success:>10}{avg_s:>10}")
    print("-" * len(header))
    print("说明：completion_rate = done / started；save_rate = saved / done；")
    print("      success_rate = (done + saved) / (done + saved + failed)。")
    print("      指标来自 /api/ops/task，仅本机/管理员可通过 /api/ops/tasks 读取。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
