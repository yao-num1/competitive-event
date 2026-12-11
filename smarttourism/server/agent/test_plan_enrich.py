# -*- coding: utf-8 -*-
"""行程数据增强测试：高德路径回填、降级、缓存与超时。

运行： python server/agent/test_plan_enrich.py
"""

from __future__ import annotations

import os
import sys
import time

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

_HERE = os.path.dirname(os.path.abspath(__file__))
_SERVER = os.path.dirname(_HERE)
if _SERVER not in sys.path:
    sys.path.insert(0, _SERVER)

from agent import plan_enrich as E  # noqa: E402
from agent.deep_plan import ScenePlan  # noqa: E402

_PASS = 0
_FAIL = 0


def check(name, condition, extra=""):
    global _PASS, _FAIL
    if condition:
        _PASS += 1
        print(f"  [PASS] {name}")
    else:
        _FAIL += 1
        print(f"  [FAIL] {name} -> {str(extra)[:300]}")


def _fact(value="免费", status="verified", source="美团实时数据"):
    return {"value": value, "status": status, "source": source}


def _item(name, start="09:00", end="11:00", duration=120):
    return {
        "name": name, "category": "景点", "planned_start": start, "planned_end": end,
        "visit_duration_min": duration,
        "ticket": _fact(), "opening": _fact("06:00-22:00"),
        "reservation": _fact("无需预约"), "session": _fact("不适用"),
        "accessibility": "有无障碍通道", "backup": "雨天改室内",
    }


def _plan(status="estimated", duration=30):
    return ScenePlan.model_validate({
        "sections": [{"items": [f"第{i + 1}章内容"]} for i in range(10)],
        "daily_plans": [{
            "day": 1, "date": "待确认", "theme": "核心体验",
            "items": [_item("西湖"), _item("龙井村", "13:00", "16:00", 180)],
            "transport_legs": [{
                "origin": "西湖", "destination": "龙井村", "mode": "打车",
                "duration_min": duration if status != "unknown" else None,
                "duration_status": status, "cost_hint": "约30元", "source": "AI推断",
            }],
            "special_support": "安排午休并减少步行",
            "cost_min": 100, "cost_max": 200, "cost_note": "AI推断参考区间",
        }],
        "map_route": ["西湖", "龙井村"],
    })


class FakePlugin:
    def __init__(self, status="ok", duration=45, calls=None, delay=0.0):
        self.amap_key = "fake-key"
        self.status = status
        self.duration = duration
        self.calls = calls if calls is not None else []
        self.delay = delay

    def execute(self, payload):
        self.calls.append(dict(payload))
        if self.delay:
            time.sleep(self.delay)
        if self.status != "ok":
            return {"status": self.status, "message": "mock"}
        return {"status": "ok", "duration": self.duration, "distance": 3.2,
                "taxi_cost": "38", "transit_cost": "4"}


class FakeRegistry:
    def __init__(self, plugin):
        self.plugin = plugin

    def get(self, name):
        return self.plugin if name == "travel_cost" else None


def test_verified_backfill():
    print("\n[1] 已核实回填与费用说明")
    E.clear_cache()
    calls = []
    plan = _plan()
    result = E.enrich_plan(plan, {"city": "杭州", "transport_mode": "taxi"},
                           FakeRegistry(FakePlugin(calls=calls)))
    leg = result["plan"].daily_plans[0].transport_legs[0]
    check("耗时回填为已核实", leg.duration_status == "verified" and leg.duration_min == 45,
          (leg.duration_status, leg.duration_min))
    check("来源标为高德实时", leg.source == "高德路径规划（实时）", leg.source)
    check("打车费用写入提示", "38" in leg.cost_hint, leg.cost_hint)
    check("模式翻译为中文", leg.mode == "打车/驾车", leg.mode)
    check("报告 ok 且计数正确", result["report"]["status"] == "ok" and
          result["report"]["verified"] == 1, result["report"])
    check("只发一次路径查询", len(calls) == 1 and calls[0]["action"] == "route", calls)
    check("查询模式为 driving", calls[0]["mode"] == "driving", calls)

    E.clear_cache()
    calls2 = []
    E.enrich_plan(_plan(), {"city": "杭州", "transport_mode": "taxi"},
                  FakeRegistry(FakePlugin(calls=calls2)))
    E.enrich_plan(_plan(), {"city": "杭州", "transport_mode": "taxi"},
                  FakeRegistry(FakePlugin(calls=calls2)))
    check("同地点二次调用命中缓存", len(calls2) == 1, calls2)


def test_skip_cases():
    print("\n[2] 跳过与降级")
    E.clear_cache()
    verified_plan = _plan(status="verified", duration=40)
    result = E.enrich_plan(verified_plan, {"city": "杭州"}, FakeRegistry(FakePlugin()))
    leg = result["plan"].daily_plans[0].transport_legs[0]
    check("已核实段不覆盖", leg.duration_min == 40 and leg.source == "AI推断", leg)
    check("无待验证段时明确说明", result["report"]["status"] == "nothing_to_verify",
          result["report"])

    not_configured = FakePlugin()
    not_configured.amap_key = ""
    skipped = E.enrich_plan(_plan(), {"city": "杭州"}, FakeRegistry(not_configured))
    check("未配置 Key 时跳过", skipped["report"]["status"] == "not_configured" and
          skipped["plan"].daily_plans[0].transport_legs[0].duration_status == "estimated",
          skipped["report"])

    unavailable = E.enrich_plan(_plan(), {"city": "杭州"}, None)
    check("无注册中心时跳过", unavailable["report"]["status"] == "unavailable")
    check("无注册中心不改计划", unavailable["plan"].daily_plans[0].transport_legs[0].duration_status
          == "estimated")

    failed = E.enrich_plan(_plan(), {"city": "杭州"}, FakeRegistry(FakePlugin(status="error")))
    check("上游失败保持原状", failed["report"]["status"] == "failed" and
          failed["report"]["skipped"] == 1 and
          failed["plan"].daily_plans[0].transport_legs[0].duration_status == "estimated",
          failed["report"])


def test_timeout():
    print("\n[3] 超时预算")
    E.clear_cache()
    started = time.monotonic()
    result = E.enrich_plan(_plan(), {"city": "杭州"}, FakeRegistry(FakePlugin(delay=0.3)),
                           timeout=0.05)
    elapsed = time.monotonic() - started
    check("超时快速返回", elapsed < 1.5, elapsed)
    check("超时计入 skipped", result["report"]["skipped"] == 1 and
          any("timeout" in reason for reason in result["report"]["reasons"]), result["report"])
    check("超时不改计划", result["plan"].daily_plans[0].transport_legs[0].duration_status
          == "estimated")


def test_mode_mapping():
    print("\n[4] 出行方式映射")
    E.clear_cache()
    cases = {"auto": "transit", "mix": "transit", "walk": "walking",
             "drive": "driving", "taxi": "driving", "unknown": "transit"}
    for transport, expected in cases.items():
        plan = _plan()
        E.enrich_plan(plan, {"city": "杭州", "transport_mode": transport},
                      FakeRegistry(FakePlugin()))
        mode = plan.daily_plans[0].transport_legs[0].mode
        label = {"transit": "公交/地铁", "walking": "步行", "driving": "打车/驾车"}[expected]
        check(f"{transport} → {expected}", mode == label, mode)


def test_transit_fallback_driving():
    print("\n[5] 公交失败回退驾车估算")
    E.clear_cache()

    class TransitFailPlugin(FakePlugin):
        def execute(self, payload):
            if payload.get("mode") == "transit":
                self.calls.append(dict(payload))
                return {"status": "error", "message": "no transit"}
            return super().execute(payload)

    calls = []
    plan = _plan()
    result = E.enrich_plan(plan, {"city": "杭州", "transport_mode": "transit"},
                           FakeRegistry(TransitFailPlugin(calls=calls)))
    leg = result["plan"].daily_plans[0].transport_legs[0]
    check("公交失败后回填驾车时长", leg.duration_status == "verified" and leg.duration_min == 45,
          (leg.duration_status, leg.duration_min))
    check("模式改为打车/驾车", leg.mode == "打车/驾车", leg.mode)
    check("来源标注驾车估算", "驾车估算" in leg.source, leg.source)
    check("记录公交→驾车回退", any("fallback_driving" in x for x in result["report"]["reasons"]),
          result["report"])


def main():
    print("=" * 60)
    print("行程数据增强测试")
    print("=" * 60)
    test_verified_backfill()
    test_skip_cases()
    test_timeout()
    test_mode_mapping()
    test_transit_fallback_driving()
    print("\n" + "=" * 60)
    print(f"结果：{_PASS} 通过 / {_FAIL} 失败")
    print("=" * 60)
    print(f"{_PASS} passed / {_FAIL} failed")
    return 0 if not _FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
