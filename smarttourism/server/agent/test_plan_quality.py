# -*- coding: utf-8 -*-
"""规划输出质量测试：事实注入、餐饮具体化、泛化餐饮替换。"""

from __future__ import annotations

import os
import sys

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

from agent import deep_plan as D  # noqa: E402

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


def main():
    print("=" * 56)
    print("规划输出质量测试")
    print("=" * 56)
    constraints = {
        "candidate_pois": {"attractions": ["灵隐寺+飞来峰", "宋城"]},
        "ticket_facts": {"灵隐飞来峰": {"ticket": "45元", "opening": "07:00-18:00",
                                      "source": "飞猪"}},
        "hotel_options": [{"name": "测试酒店", "star": "舒适型", "price": "200"}],
        "food_meals": [{"name": "东坡肉"}, {"name": "西湖醋鱼"}],
    }
    summary = D._candidate_summary(constraints)
    check("门票事实模糊匹配", "45元" in summary and "飞猪" in summary, summary)
    check("酒店候选进入上下文", "测试酒店" in summary, summary)
    check("美食候选进入上下文", "东坡肉" in summary, summary)

    first = D._dining_item(1, constraints)
    second = D._dining_item(2, constraints)
    check("餐饮使用具体菜名", first.name == "午餐：东坡肉", first.name)
    check("不同日期不重复菜品", second.name == "午餐：西湖醋鱼", second.name)

    generic = D._dining_item(1, {})
    check("无美食数据保留明确占位", "午餐与周边漫步" in generic.name, generic.name)

    budget = D._budget_context({"special_needs": "人均1200以内", "travelers": "2人"})
    check("人均预算换算总预算", budget.get("limit") == 2400 and budget.get("per_person") == 1200, budget)
    budget2 = D._budget_context({"total_budget": 5000, "travelers": "2人"})
    check("总预算优先于人均解析", budget2.get("limit") == 5000, budget2)

    daily = D.DailyPlan(day=1, date="待确认", theme="测试", items=[
        D._dining_item(1, {})], transport_legs=[])
    plans = [daily]
    D._upgrade_generic_dining(plans, constraints)
    check("泛化餐饮被确定性替换", plans[0].items[0].name == "午餐：东坡肉",
          plans[0].items[0].name)

    # 定向修复：只重写第 2 天，第 1 天保持不动。
    from types import SimpleNamespace
    previous = SimpleNamespace(daily_plans=[
        D.DailyPlan(day=1, date="待确认", theme="原主题",
                    items=[D._dining_item(1, constraints)], transport_legs=[]),
        D.DailyPlan(day=2, date="待确认", theme="原主题",
                    items=[D._dining_item(2, constraints)], transport_legs=[]),
    ])
    calls = []
    original = D._generate_daily_batch

    def fake_batch(*args, **kwargs):
        calls.append((args[2], args[3]))
        return {"data": SimpleNamespace(daily_plans=[
            D.DailyPlan(day=2, date="待确认", theme="修复主题",
                        items=[D._dining_item(2, constraints)], transport_legs=[]),
        ])}

    D._generate_daily_batch = fake_batch
    try:
        repaired, meta = D._targeted_repair_days(
            previous, {"days": [2], "sections": []}, lambda *a, **k: {},
            "需求", {"days": 2, "food_meals": constraints["food_meals"]},
            {}, "day2 需要修复", None)
    finally:
        D._generate_daily_batch = original
    check("定向修复只请求第2天", calls == [(2, 2)], calls)
    check("未受影响天保持原主题", repaired[0].theme == "原主题", repaired[0].theme)
    check("目标天已重写", repaired[1].theme == "修复主题", repaired[1].theme)

    day1 = D._deterministic_day(1, set(), {})
    day2 = D._deterministic_day(2, set(), {})
    sections = [D.PlanSection(items=[f"第{i + 1}章内容"]) for i in range(10)]
    sections[7] = D.PlanSection(items=["全程合计：5000元（来源：AI推断）"])
    section_plan = D.ScenePlan(
        sections=sections, daily_plans=[day1, day2],
        map_route=[day1.items[0].name, day2.items[0].name])
    section_report = D.validate_executability(section_plan, {"total_budget": 1000})
    check("第8章预算超限能被识别", any(e.startswith("section8.budget_exceeds")
                                for e in section_report["errors"]), section_report)

    chain_day = D._deterministic_day(1, set(), {})
    chain_day.items = [chain_day.items[0], D._dining_item(1, constraints)]
    chain_day.transport_legs = [D.TransportLeg(
        origin=chain_day.items[0].name, destination=chain_day.items[1].name,
        mode="公交", duration_min=120, duration_status="verified",
        cost_hint="约5元", source="高德路径规划（实时）")]
    chain_plan = D.ScenePlan(
        sections=[D.PlanSection(items=["占位"]) for _ in range(10)],
        daily_plans=[chain_day],
        map_route=[chain_day.items[0].name, chain_day.items[1].name])
    chain = D._time_chain_snapshot(chain_plan)
    check("时间链能识别换乘不足", any("insufficient_transfer" in w for w in chain["warnings"]), chain)
    check("时间链可生成 critic 可读文本", "D1:" in D._time_chain_prompt(chain), chain)

    # 修复候选超预算时直接拒绝，保留原计划。
    over_previous = SimpleNamespace(daily_plans=[
        D.DailyPlan(day=1, date="待确认", theme="原主题",
                    items=[D._dining_item(1, constraints)], transport_legs=[],
                    cost_min=100, cost_max=100),
        D.DailyPlan(day=2, date="待确认", theme="原主题",
                    items=[D._dining_item(2, constraints)], transport_legs=[],
                    cost_min=100, cost_max=100),
    ])

    def over_batch(*args, **kwargs):
        return {"data": SimpleNamespace(daily_plans=[
            D.DailyPlan(day=2, date="待确认", theme="修复主题",
                        items=[D._dining_item(2, constraints)], transport_legs=[],
                        cost_min=9000, cost_max=9999),
        ])}

    D._generate_daily_batch = over_batch
    rejected = False
    try:
        D._targeted_repair_days(
            over_previous, {"days": [2], "sections": []}, lambda *a, **k: {},
            "需求", {"days": 2, "total_budget": 1000, "food_meals": constraints["food_meals"]},
            {}, "day2 需要修复", None)
    except D.RepairRejected:
        rejected = True
    finally:
        D._generate_daily_batch = original
    check("修复候选超预算被拒绝", rejected)

    lodging = D._lodging_estimate({
        "days": 4, "travelers": "2人",
        "hotel_options": [{"price": "¥173"}, {"price": "¥227"}],
    })
    check("住宿估算按 3 晚/1 间计算", lodging.get("nights") == 3 and
          lodging.get("rooms") == 1 and lodging.get("min") == 519, lodging)

    lodging_day1 = D._deterministic_day(1, set(), {})
    lodging_day2 = D._deterministic_day(2, set(), {})
    lodging_plan = D.ScenePlan(
        sections=[D.PlanSection(items=["占位"]) for _ in range(10)],
        daily_plans=[lodging_day1, lodging_day2],
        map_route=[lodging_day1.items[0].name, lodging_day2.items[0].name])
    lodging_data = {
        "days": 2, "travelers": "2人", "total_budget": 700,
        "budget_include_lodging": True,
        "hotel_options": [{"price": "173"}],
    }
    lodging_report = D.validate_executability(lodging_plan, lodging_data)
    check("预算含住宿时住宿超限变为硬错误", any(
        e.startswith("budget_exceeds_lodging") for e in lodging_report["errors"]), lodging_report)

    # 输出质量修复：夜场、返程主题、午餐时长
    show_day = D.DailyPlan(day=1, date="待确认", theme="核心体验", items=[
        D._dining_item(1, constraints), D._deterministic_day(1, set(), {}).items[0],
    ], transport_legs=[])
    show_day.items[1].name = "宋城"
    show_plan = [show_day]
    D._apply_output_quality_fixes(show_plan, {"days": 1, "special_needs": "夜游演出"})
    check("宋城夜场被排到最后", show_plan[0].items[-1].name == "宋城", show_plan[0].items)
    check("宋城夜场留足 210 分钟", show_plan[0].items[-1].visit_duration_min == 210,
          show_plan[0].items[-1].visit_duration_min)
    check("宋城夜场不早于 18:00", show_plan[0].items[-1].planned_start >= "18:00",
          show_plan[0].items[-1].planned_start)

    last_day = D._deterministic_day(2, set(), {})
    last_day.theme = "抵达与初探"
    D._apply_output_quality_fixes([last_day], {"days": 2})
    check("最后一天主题改为返程", last_day.theme == "返程与收尾", last_day.theme)

    lunch_day = D.DailyPlan(day=1, date="待确认", theme="测试", items=[
        D._dining_item(1, constraints)], transport_legs=[])
    lunch_day.items[0].planned_start = "12:00"
    lunch_day.items[0].planned_end = "14:30"
    lunch_day.items[0].visit_duration_min = 150
    D._normalize_day_times(lunch_day)
    check("午餐时长压到 90 分钟内", lunch_day.items[0].visit_duration_min <= 90,
          lunch_day.items[0].visit_duration_min)

    print(f"\n{'=' * 56}\n质量测试: {_PASS} passed / {_FAIL} failed\n{'=' * 56}")
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
