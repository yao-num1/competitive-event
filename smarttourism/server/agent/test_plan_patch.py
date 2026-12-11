# -*- coding: utf-8 -*-
"""结构化行程修改（patch）测试：确定性修改、逐条拒绝、只拦新引入的硬错误。

运行： python server/agent/test_plan_patch.py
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

from agent import plan_patch as P  # noqa: E402
from agent.deep_plan import ScenePlan, render_scene_plan  # noqa: E402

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


def _plan(days=2, duplicate=False):
    pairs = [("西湖", "龙井村"), ("孤山", "中国茶叶博物馆"), ("南宋御街", "清河坊")]
    daily = []
    for day in range(1, days + 1):
        first, second = pairs[min(day - 1, len(pairs) - 1)]
        if duplicate and day == 2:
            first = "西湖"
        daily.append({
            "day": day, "date": "待确认", "theme": f"第{day}天主题",
            "items": [_item(first), _item(second, "13:00", "16:00", 180)],
            "transport_legs": [{
                "origin": first, "destination": second, "mode": "打车",
                "duration_min": 30, "duration_status": "estimated",
                "cost_hint": "约30元", "source": "AI推断",
            }],
            "special_support": "安排午休并减少步行",
            "cost_min": 100, "cost_max": 200, "cost_note": "AI推断参考区间",
        })
    return ScenePlan.model_validate({
        "sections": [{"items": [f"第{i + 1}章内容"]} for i in range(10)],
        "daily_plans": daily,
        "map_route": ["西湖", "龙井村"],
    })


def test_theme_and_budget():
    print("\n[1] 主题 / 预算 / 支持措施")
    result = P.apply_patch(_plan(), [
        {"op": "set_theme", "day": 2, "theme": "博物馆日"},
        {"op": "set_budget", "day": 1, "cost_min": 300, "cost_max": 500},
        {"op": "set_support", "day": 1, "text": "12:30 午休，减少步行"},
    ], {"days": 2})
    check("三条操作全部成功", result["ok"] and len(result["applied"]) == 3, result)
    day2 = result["plan"].daily_plans[1]
    day1 = result["plan"].daily_plans[0]
    check("主题已改", day2.theme == "博物馆日", day2.theme)
    check("预算已改", day1.cost_min == 300 and day1.cost_max == 500, (day1.cost_min, day1.cost_max))
    check("支持措施已改", day1.special_support.startswith("12:30"), day1.special_support)

    scaled = P.apply_patch(_plan(), [{"op": "set_budget_tier", "tier": "经济"}], {"days": 2})
    check("经济档下调区间", scaled["ok"] and scaled["plan"].daily_plans[0].cost_max < 200,
          scaled["plan"].daily_plans[0].cost_max if scaled["plan"] else scaled)
    luxury = P.apply_patch(_plan(), [{"op": "set_budget_tier", "tier": "豪华"}], {"days": 2})
    check("豪华档上调区间", luxury["ok"] and luxury["plan"].daily_plans[0].cost_max > 200)
    bad_tier = P.apply_patch(_plan(), [{"op": "set_budget_tier", "tier": "随便"}], {"days": 2})
    check("未知档位被拒", not bad_tier["ok"] and bad_tier["rejected"][0]["code"] == "patch_unknown_tier",
          bad_tier["rejected"])


def test_items():
    print("\n[2] 活动增删改与交通段同步")
    added = P.apply_patch(_plan(), [{"op": "add_item", "day": 1,
                                     "item": _item("灵隐寺", "16:30", "17:30", 60)}], {"days": 2})
    check("新增活动成功", added["ok"] and len(added["plan"].daily_plans[0].items) == 3, added)
    check("交通段随活动补齐", len(added["plan"].daily_plans[0].transport_legs) == 2,
          added["plan"].daily_plans[0].transport_legs)
    check("新段标为未核实", added["plan"].daily_plans[0].transport_legs[-1].duration_status == "unknown")

    removed = P.apply_patch(_plan(), [{"op": "remove_item", "day": 1, "index": 0}], {"days": 2})
    check("删除活动成功", removed["ok"] and len(removed["plan"].daily_plans[0].items) == 1)
    check("剩余段清空", removed["plan"].daily_plans[0].transport_legs == [])

    empty = P.apply_patch(_plan(), [{"op": "remove_item", "day": 1, "index": 0},
                                    {"op": "remove_item", "day": 1, "index": 0}], {"days": 2})
    check("空天被拒且保留一项", not empty["ok"] and empty["rejected"][0]["code"] == "patch_day_empty",
          empty["rejected"])

    full = _plan()
    for extra_name in ("灵隐寺", "雷峰塔", "河坊街"):
        step = P.apply_patch(full, [{"op": "add_item", "day": 1,
                                     "item": _item(extra_name, "17:00", "18:00", 60)}], {"days": 2})
        check(f"连续新增 {extra_name}", step["ok"], step)
        if step["ok"]:
            full = step["plan"]
    overflow = P.apply_patch(full, [{"op": "add_item", "day": 1, "item": _item("多余")}], {"days": 2})
    check("超上限被拒", not overflow["ok"] and overflow["rejected"][0]["code"] == "patch_items_overflow",
          overflow["rejected"])

    moved = P.apply_patch(_plan(), [{"op": "move_item", "from_day": 1, "index": 1, "to_day": 2}],
                          {"days": 2})
    check("跨天移动成功", moved["ok"] and len(moved["plan"].daily_plans[0].items) == 1 and
          len(moved["plan"].daily_plans[1].items) == 3, moved)

    replaced = P.apply_patch(_plan(), [{"op": "replace_item", "day": 1, "index": 0,
                                        "item": _item("灵隐寺", "09:00", "11:00", 120)}], {"days": 2})
    check("替换活动成功", replaced["ok"] and replaced["plan"].daily_plans[0].items[0].name == "灵隐寺")
    check("替换后路线自动修补", replaced["ok"] and "灵隐寺" in replaced["plan"].map_route,
          replaced["plan"].map_route if replaced["plan"] else replaced)

    bad_index = P.apply_patch(_plan(), [{"op": "remove_item", "day": 1, "index": 9}], {"days": 2})
    check("越界索引被拒", not bad_index["ok"] and
          bad_index["rejected"][0]["code"] == "patch_index_out_of_range", bad_index["rejected"])


def test_route_and_days():
    print("\n[3] 地图路线 / 删天 / 结构校验")
    route = P.apply_patch(_plan(), [{"op": "set_map_route",
                                     "points": ["西湖", "龙井村", "孤山"]}], {"days": 2})
    check("路线改为三个点", route["ok"] and route["plan"].map_route == ["西湖", "龙井村", "孤山"],
          route["plan"].map_route if route["plan"] else route)
    missing = P.apply_patch(_plan(), [{"op": "set_map_route", "points": ["西湖", "苏州"]}], {"days": 2})
    check("路线含不存在地点被拒", not missing["ok"] and any(
        error.startswith("patch_route_missing:") for error in missing["errors"]), missing["errors"])
    too_few = P.apply_patch(_plan(), [{"op": "set_map_route", "points": ["西湖"]}], {"days": 2})
    check("路线少于两点被拒", not too_few["ok"] and
          any(error.startswith("patch_route_count") for error in too_few["errors"]), too_few["errors"])

    deleted = P.apply_patch(_plan(days=3), [{"op": "delete_day", "day": 2},
                                            {"op": "set_map_route",
                                             "points": ["西湖", "龙井村"]}], {"days": 3})
    check("删天后重新编号", deleted["ok"] and [d.day for d in deleted["plan"].daily_plans] == [1, 2],
          deleted)
    check("删天同步天数", deleted["days"] == 2)
    last = P.apply_patch(_plan(days=1), [{"op": "delete_day", "day": 1}], {"days": 1})
    check("最后一天不可删", not last["ok"] and last["rejected"][0]["code"] == "patch_last_day")


def test_error_semantics():
    print("\n[4] 只拦「新引入」的硬错误")
    duplicated = _plan(days=2, duplicate=True)
    base = P.apply_patch(duplicated, [{"op": "set_theme", "day": 1, "theme": "新主题"}], {"days": 2})
    check("原有重复景点不阻断无关修改", base["ok"], base)
    check("原有错误被记录", any("route_duplicate_poi" in error for error in base["pre_existing_errors"]),
          base["pre_existing_errors"])
    introduced = P.apply_patch(_plan(), [{"op": "replace_item", "day": 2, "index": 0,
                                          "item": _item("西湖", "09:00", "11:00", 120)}], {"days": 2})
    check("本次修改引入重复景点被拒", not introduced["ok"] and
          any("route_duplicate_poi" in error for error in introduced["errors"]), introduced["errors"])

    unknown = P.apply_patch(_plan(), [{"op": "nonsense"}], {"days": 2})
    check("未知操作被逐条拒绝", not unknown["ok"] and unknown["rejected"][0]["code"] == "patch_unknown_op")

    invalid_item = P.apply_patch(_plan(), [{"op": "add_item", "day": 1, "item": {"name": "x"}}],
                                 {"days": 2})
    check("非法活动对象被拒且不影响其它", not invalid_item["ok"] and
          invalid_item["rejected"][0]["code"] == "patch_apply_failed", invalid_item["rejected"])


def test_render_and_parse():
    print("\n[5] 修改后可渲染 + 入参兼容")
    result = P.apply_patch(_plan(), [{"op": "set_theme", "day": 1, "theme": "第一天"}], {"days": 2})
    text = render_scene_plan(result["plan"])
    headings = [line for line in text.splitlines() if line.startswith("**") and "、" in line]
    check("修改后仍可渲染十一章", len(headings) == 11, len(headings))
    check("地图路线保留", "地图路线：西湖 → 龙井村" in text)

    check("数组入参", len(P.parse_ops([{"op": "set_theme"}])) == 1)
    check("ops 包装入参", len(P.parse_ops({"ops": [{"op": "a"}, {"op": "b"}]})) == 2)
    check("单对象入参", P.parse_ops({"op": "set_theme"}) == [{"op": "set_theme"}])
    check("空入参", P.parse_ops(None) == [] and P.parse_ops("bad") == [])


def main():
    print("=" * 60)
    print("结构化行程修改测试")
    print("=" * 60)
    test_theme_and_budget()
    test_items()
    test_route_and_days()
    test_error_semantics()
    test_render_and_parse()
    print("\n" + "=" * 60)
    print(f"结果：{_PASS} 通过 / {_FAIL} 失败")
    print("=" * 60)
    print(f"{_PASS} passed / {_FAIL} failed")
    return 0 if not _FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
