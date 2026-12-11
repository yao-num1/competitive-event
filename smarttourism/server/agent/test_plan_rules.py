# -*- coding: utf-8 -*-
"""规划规则目录测试：章节单一事实源、错误目录、开放窗口与天气软约束。

运行： python server/agent/test_plan_rules.py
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
_SERVER = os.path.dirname(_HERE)
if _SERVER not in sys.path:
    sys.path.insert(0, _SERVER)

from agent import plan_rules as R  # noqa: E402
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


def _fact(value="暂未核实", status="unknown", source=""):
    return {"value": value, "status": status, "source": source}


def _item(name, start, end, duration, opening=None):
    return {
        "name": name, "category": "景点", "planned_start": start, "planned_end": end,
        "visit_duration_min": duration,
        "ticket": _fact("免费", "verified", "美团实时数据"),
        "opening": opening or _fact("06:00-22:00", "verified", "美团实时数据"),
        "reservation": _fact("无需预约", "verified", "美团实时数据"),
        "session": _fact("不适用", "verified"),
        "accessibility": "有无障碍通道", "backup": "雨天改室内",
    }


def _plan(items=None, support="安排午休并减少步行", days=2):
    daily = []
    pairs = [("西湖", "龙井村"), ("孤山", "中国茶叶博物馆"), ("南宋御街", "清河坊")]
    for day in range(1, days + 1):
        first, second = pairs[day - 1]
        daily.append({
            "day": day, "date": "待确认", "theme": "核心体验",
            "items": items or [_item(first, "09:00", "11:00", 120), _item(second, "13:00", "16:00", 180)],
            "transport_legs": [{
                "origin": first, "destination": second, "mode": "打车",
                "duration_min": 30, "duration_status": "estimated",
                "cost_hint": "约30元", "source": "AI推断",
            }],
            "special_support": support,
            "cost_min": 100, "cost_max": 200, "cost_note": "AI推断参考区间",
        })
    return ScenePlan.model_validate({
        "sections": [{"items": [f"第{i + 1}章内容"]} for i in range(10)],
        "daily_plans": daily,
        "map_route": ["西湖", "龙井村"],
    })


def test_single_source():
    print("\n[1] 章节与规则单一事实源")
    prompt = R.sections_prompt()
    check("prompt 覆盖全部章节标题", all(title in prompt for title in R.SECTION_TITLES), prompt)
    check("prompt 含最终地图路线", "十一、最终地图路线" in prompt)
    check("章节数为 11", R.section_count() == 11, R.section_count())
    check("规则 id 唯一", len(R.rule_ids()) == len(set(R.rule_ids())))
    deep_prompt = R.constraints_prompt("deep")
    check("深链路 prompt 覆盖全部规则", all(rule.id in deep_prompt for rule in R.PLAN_RULES))
    legacy_prompt = R.constraints_prompt("legacy")
    check("legacy prompt 只含适用规则", all(
        rule.id in legacy_prompt for rule in R.PLAN_RULES if "legacy" in rule.scope))
    check("版本号稳定", isinstance(R.RULES_VERSION, str) and R.RULES_VERSION.count(".") == 2)


def test_error_catalog():
    print("\n[2] 错误码目录与修复建议")
    known = [
        "day1.item1.ticket_source_missing",
        "day1.item1.ticket_unknown_precise_value",
        "days_mismatch:第2天",
        "route_duplicate_poi:西湖@day1/day2",
        "budget_exceeds:6000/1000",
        "day1.senior_intensity_item_duration:180min",
        "day1.item1.opening_outside_verified_window",
        "day1.accessibility_missing",
        "map_route_mismatch:苏州",
        "unsourced_price_line:12",
    ]
    for code in known:
        hint = R.fix_hint(code)
        check(f"有可执行建议：{code}", bool(hint) and "修正" not in hint, hint)
    check("未知错误码也有兜底建议", bool(R.fix_hint("something_new")))
    explained = R.explain_errors(known)
    check("反馈去重且可读", len(explained) > 20 and explained.count("；") <= len(known))


def test_open_window():
    print("\n[3] 开放时间解析与交叉校验")
    check("标准格式可解析", R.parse_open_window("09:00-17:30") == (540, 1050),
          R.parse_open_window("09:00-17:30"))
    check("全角/波浪线可解析", R.parse_open_window("09:00～17:30") == (540, 1050))
    check("全天可解析", R.parse_open_window("全天开放") == (0, 1440))
    check("跨夜窗口顺延", R.parse_open_window("18:00-02:00") == (1080, 26 * 60),
          R.parse_open_window("18:00-02:00"))
    check("解析不了返回 None", R.parse_open_window("以现场为准") is None)
    check("窗口内判定", R.in_open_window((540, 1050), 600, 720) is True)
    check("窗口外判定", R.in_open_window((540, 1050), 1020, 1080) is False)
    check("无效时间不下判断", R.in_open_window((540, 1050), None, 720) is None)

    plan = _plan()
    check("已核实窗口内计划无错", R.opening_window_errors(plan) == [], R.opening_window_errors(plan))

    outside_items = [
        _item("西湖", "21:00", "22:30", 90, opening=_fact("09:00-17:30", "verified", "美团实时数据")),
        _item("龙井村", "09:00", "11:00", 120),
    ]
    outside = _plan(items=outside_items)
    check("窗口外计划可确定识别", "day1.item1.opening_outside_verified_window" in
          R.opening_window_errors(outside), R.opening_window_errors(outside))

    unknown_items = [
        _item("西湖", "21:00", "22:30", 90, opening=_fact("暂未核实", "unknown")),
        _item("龙井村", "09:00", "11:00", 120),
    ]
    check("未核实窗口不重复判错", R.opening_window_errors(_plan(items=unknown_items)) == [])

    overnight_items = [
        _item("夜游码头", "23:00", "23:59", 59, opening=_fact("18:00-02:00", "verified", "美团实时数据")),
        _item("龙井村", "09:00", "11:00", 120),
    ]
    check("跨夜窗口内不误杀", R.opening_window_errors(_plan(items=overnight_items)) == [])


def test_weather():
    print("\n[4] 天气推导与软约束")
    check("暴雨推导降雨", R.weather_flags_from_text("明日暴雨，25℃") == ["降雨"])
    check("温度推导高温", "高温" in R.weather_flags_from_text("晴", 36))
    check("低温不推导高温", R.weather_flags_from_text("晴", 26) == [])
    check("缺雨具时报告缺口", R.weather_measure_gap("降雨", "天气有雨，注意防晒"))
    check("有室内备选时不报缺口", not R.weather_measure_gap("降雨", "备好雨具与防滑鞋，室内备选"))
    check("未登记标记不报缺口", not R.weather_measure_gap("台风", "任意文本"))

    quiet = _plan(support="安排午休并减少步行")
    flagged = {"weather_flags": ["降雨", "高温"]}
    warnings = R.extra_constraint_report(quiet, flagged)["warnings"]
    check("天气缺口进入可见警告", "weather_rain_unaddressed" in warnings and
          "weather_heat_unaddressed" in warnings, warnings)
    addressed = _plan(support="备好雨具、防滑鞋与室内备选；遮阴补水，避开午间户外")
    check("措施齐全时不报警", R.extra_constraint_report(addressed, flagged)["warnings"] == [],
          R.extra_constraint_report(addressed, flagged))
    check("无天气标记时零噪音", R.extra_constraint_report(quiet, {})["warnings"] == [])

    from agent import deep_plan as D
    hard = D.validate_executability(quiet, {"days": 2, "weather_flags": ["降雨"]})
    check("预报窗口内的天气进入硬约束", "day1.rain_support_missing" in hard["errors"], hard)
    soft = D.validate_executability(quiet, {"days": 2, "weather_flags_soft": ["降雨"]})
    check("不确定天气只作警告", "day1.rain_support_missing" not in soft["errors"] and
          "weather_rain_unaddressed" in soft["warnings"], soft)


def test_special_text():
    print("\n[5] 特殊需求归一化")
    data = {"special_needs": "两位老人", "scenario": "避开高温", "weather_flags": ["降雨"]}
    text = R.effective_special_text(data)
    check("合并用户与天气约束", "老人" in text and "高温" in text and "降雨" in text, text)
    check("空数据不报错", R.effective_special_text(None) == "")


def test_validator_parity():
    print("\n[6] 结构化与 Legacy 校验一致性（同一份渲染稿）")
    from agent import deep_plan as D
    plan = _plan()
    text = D.render_scene_plan(plan)
    structured = D.validate_executability(plan, {"days": 2})
    legacy = D.validate_legacy_executability(text, {"days": 2})
    check("同一份计划两边都无硬错误", not structured["errors"] and not legacy["errors"],
          (structured["errors"], legacy["errors"]))

    payload = plan.model_dump()
    payload["daily_plans"][1]["items"][0]["name"] = "西湖"
    duplicate = D.ScenePlan.model_validate(payload)
    s_dup = D.validate_executability(duplicate, {"days": 2})
    l_dup = D.validate_legacy_executability(D.render_scene_plan(duplicate), {"days": 2})
    check("重复景点两边都能识别",
          any("route_duplicate_poi" in error for error in s_dup["errors"]) and
          any("route_duplicate_poi" in error for error in l_dup["errors"]),
          (s_dup["errors"][:3], l_dup["errors"][:3]))

    s_budget = D.validate_executability(plan, {"days": 2, "total_budget": 100})
    l_budget = D.validate_legacy_executability(
        text + "\n全程合计：400 元（来源：AI推断）", {"days": 2, "total_budget": 100})
    check("超预算两边都能识别",
          any(error.startswith("budget_exceeds") for error in s_budget["errors"]) and
          any(error.startswith("budget_exceeds") for error in l_budget["errors"]),
          (s_budget["errors"][:3], l_budget["errors"][:3]))


def main():
    print("=" * 60)
    print("规划规则目录测试")
    print("=" * 60)
    test_single_source()
    test_error_catalog()
    test_open_window()
    test_weather()
    test_special_text()
    test_validator_parity()
    print("\n" + "=" * 60)
    print(f"结果：{_PASS} 通过 / {_FAIL} 失败")
    print("=" * 60)
    print(f"{_PASS} passed / {_FAIL} failed")
    return 0 if not _FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
