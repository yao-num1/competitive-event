# -*- coding: utf-8 -*-
"""
任务事件与任务看板测试：完成率算得对，且没数据时不造假。

覆盖：
  1. accepted / done / saved / failed 五个阶段可落库，非法阶段被拒；
  2. completion_rate = done / accepted；
  3. save_rate = saved / done；
  4. success_rate = (done + saved) / (done + saved + failed)；
  5. 空库返回 total_events=0、funnel 为空，不编造数字。

用 data/ 下的临时库，不碰主库、不启动服务、不调模型。

运行：  python server/test_task_events.py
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
_ROOT = os.path.dirname(_HERE)
for p in (_HERE, _ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

_TEST_DB = os.path.join(_ROOT, "data", "_test_task_events.db")
os.environ["SMARTTOURISM_DB"] = _TEST_DB

import database as db  # noqa: E402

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
    print("任务事件与任务看板测试")
    print("=" * 56)
    db.init_db()

    empty = db.get_task_stats(7)
    check("空库 total_events=0", empty["total_events"] == 0, empty)
    check("空库 funnel 为空", empty["funnel"] == {}, empty)

    # plan：2 次 accepted，2 次 started，1 次 done，1 次 saved，1 次 failed
    db.save_task_event("u1", "plan", "accepted", session_id="s1")
    db.save_task_event("u1", "plan", "accepted", session_id="s1")
    db.save_task_event("u1", "plan", "started", duration_ms=0)
    db.save_task_event("u1", "plan", "started", duration_ms=0)
    db.save_task_event("u1", "plan", "done", duration_ms=12000, session_id="s1")
    db.save_task_event("u1", "plan", "saved", duration_ms=0, session_id="s1")
    db.save_task_event("u1", "plan", "failed", duration_ms=30000, detail={"error": "timeout"})
    # marketing：1 accepted / 1 started / 1 done
    db.save_task_event("u1", "marketing", "accepted")
    db.save_task_event("u1", "marketing", "started")
    db.save_task_event("u1", "marketing", "done", duration_ms=6000)

    stats = db.get_task_stats(7)
    plan = stats["funnel"]["plan"]
    mkt = stats["funnel"]["marketing"]

    check("plan accepted=2", plan["accepted"] == 2, plan)
    check("plan started=2", plan["started"] == 2, plan)
    check("plan done=1", plan["done"] == 1, plan)
    check("plan saved=1", plan["saved"] == 1, plan)
    check("plan failed=1", plan["failed"] == 1, plan)
    check("plan 完成率=50%", plan["completion_rate"] == 50.0, plan)
    check("plan 保存率=100%", plan["save_rate"] == 100.0, plan)
    check("plan 成功率=66.7%（2 成功 / 3 有结果）", plan["success_rate"] == 66.7, plan)
    check("marketing 完成率=100%", mkt["completion_rate"] == 100.0, mkt)
    check("marketing 保存率=0%（有 done 无 saved）", mkt["save_rate"] == 0.0, mkt)
    check("plan 均耗时=12000ms（只算 done）", stats["avg_duration_ms"]["plan"] == 12000.0, stats)

    try:
        db.save_task_event("u1", "plan", "not-a-stage")
        check("非法阶段被拒", False, "没有抛异常")
    except ValueError:
        check("非法阶段被拒", True)

    for suffix in ("", "-wal", "-shm"):
        try:
            p = _TEST_DB + suffix
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            pass

    print(f"\n{'=' * 56}\n任务事件: {_PASS} passed / {_FAIL} failed\n{'=' * 56}")
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
