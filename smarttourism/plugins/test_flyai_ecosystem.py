# -*- coding: utf-8 -*-
"""FlyAI 生态测试：持久缓存、熔断、额度降级。"""

from __future__ import annotations

import os
import sys
import tempfile

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

_HERE = os.path.dirname(os.path.abspath(__file__))
_SERVER = os.path.dirname(_HERE)
for p in (_HERE, _SERVER):
    if p not in sys.path:
        sys.path.insert(0, p)

from plugins.flyai import FlyAIPlugin  # noqa: E402

_PASS = 0
_FAIL = 0


def check(name, cond, extra=""):
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  [PASS] {name}")
    else:
        _FAIL += 1
        print(f"  [FAIL] {name} -> {str(extra)[:200]}")


def _ok(args, timeout):
    return {"status": "ok", "data": {"itemList": [
        {"name": "测试酒店", "price": "¥200", "address": "杭州", "rating": "4.8"}
    ]}}


def main():
    print("=" * 56)
    print("FlyAI 生态测试")
    print("=" * 56)
    with tempfile.TemporaryDirectory() as tmp:
        cache_file = os.path.join(tmp, "cache.json")
        p = FlyAIPlugin({"cache_file": cache_file, "daily_limit": 0,
                         "quota_file": os.path.join(tmp, "usage.json")})
        calls = {"n": 0}

        def fake(args, timeout):
            calls["n"] += 1
            return _ok(args, timeout)

        p._run_once = fake
        first = p.execute({"action": "search_hotel", "city": "杭州"})
        second = p.execute({"action": "search_hotel", "city": "杭州"})
        check("首次调用成功", first.get("status") == "ok", first)
        check("第二次命中缓存", second.get("cached") is True, second)
        check("缓存不重复启动 CLI", calls["n"] == 1, calls)
        check("缓存写入磁盘", os.path.exists(cache_file), cache_file)

        p2 = FlyAIPlugin({"cache_file": cache_file, "daily_limit": 0,
                          "quota_file": os.path.join(tmp, "usage.json")})
        p2._run_once = fake
        third = p2.execute({"action": "search_hotel", "city": "杭州"})
        check("重启后仍命中持久缓存", third.get("cached") is True, third)
        check("持久缓存不重复调用", calls["n"] == 1, calls)

    with tempfile.TemporaryDirectory() as tmp:
        p3 = FlyAIPlugin({"cache_file": os.path.join(tmp, "c.json"), "daily_limit": 0,
                          "quota_file": os.path.join(tmp, "u.json")})
        p3._run_once = lambda args, timeout: {"status": "error", "message": "boom"}
        for i in range(3):
            p3.execute({"action": "keyword", "query": f"失败查询{i}"})
        health = p3.health()
        check("连续失败触发熔断", health.get("circuit_open") is True, health)
        fast = p3.execute({"action": "keyword", "query": "熔断后查询"})
        check("熔断期快速失败", fast.get("error_code") == "circuit_open", fast)

    with tempfile.TemporaryDirectory() as tmp:
        p4 = FlyAIPlugin({"cache_file": os.path.join(tmp, "c.json"), "daily_limit": 1,
                          "quota_file": os.path.join(tmp, "u.json")})
        p4._run_once = _ok
        ok1 = p4.execute({"action": "keyword", "query": "第一次"})
        denied = p4.execute({"action": "keyword", "query": "第二次"})
        check("额度内可调用", ok1.get("status") == "ok", ok1)
        check("额度耗尽自动降级", denied.get("status") == "quota_exhausted", denied)
        q = p4.quota.status()
        check("额度状态可观测", q.get("exhausted") is True and q.get("limit") == 1, q)

    with tempfile.TemporaryDirectory() as tmp:
        p5 = FlyAIPlugin({"cache_file": os.path.join(tmp, "c.json"), "daily_limit": 10,
                          "quota_file": os.path.join(tmp, "u.json")})
        p5._run_once = _ok
        for i in range(8):
            p5.execute({"action": "keyword", "query": f"接近额度{i}"})
        low = p5.quota.status()
        denied_low = p5.execute({"action": "keyword", "query": "低额度再调用"})
        check("接近额度标记 degraded", low.get("degraded") is True and low.get("remaining") == 2, low)
        check("接近额度自动降级", denied_low.get("status") == "quota_exhausted", denied_low)

    print(f"\n{'=' * 56}\nFlyAI 生态: {_PASS} passed / {_FAIL} failed\n{'=' * 56}")
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
