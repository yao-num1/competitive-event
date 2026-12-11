# -*- coding: utf-8 -*-
"""规划主图（LangGraph）测试：条件边回炉、事件、取消、checkpointer 与清单清洗。

运行： python server/agent/test_plan_graph.py
"""

from __future__ import annotations

import os
import sys
import threading

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

_HERE = os.path.dirname(os.path.abspath(__file__))
_SERVER = os.path.dirname(_HERE)
if _SERVER not in sys.path:
    sys.path.insert(0, _SERVER)

from agent import plan_graph as G  # noqa: E402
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


def _plan():
    return ScenePlan.model_validate({
        "sections": [{"items": [f"第{i + 1}章内容"]} for i in range(10)],
        "daily_plans": [{
            "day": 1, "date": "待确认", "theme": "核心体验",
            "items": [_item("西湖"), _item("龙井村", "13:00", "16:00", 180)],
            "transport_legs": [{
                "origin": "西湖", "destination": "龙井村", "mode": "打车",
                "duration_min": 30, "duration_status": "estimated",
                "cost_hint": "约30元", "source": "AI推断",
            }],
            "special_support": "安排午休并减少步行",
            "cost_min": 100, "cost_max": 200, "cost_note": "AI推断参考区间",
        }],
        "map_route": ["西湖", "龙井村"],
    })


def _deps(**overrides):
    events = []

    def planner(state):
        return {"items": [{"rule_id": "R-DAILY", "requirement": "逐日可执行",
                           "keywords": ["西湖"], "hacked": True},
                          {"rule_id": "R-UNKNOWN", "requirement": "未知规则"}]}

    def draft(state):
        return {"plan": _plan(), "report": {"status": "passed", "errors": []}}

    def validate(plan, ctx):
        return {"status": "passed", "errors": [], "warnings": []}

    def critic(state):
        return {"pass": True, "failed_checks": [], "feedback": ""}

    base = dict(
        planner_fn=planner, draft_fn=draft, validate_fn=validate,
        critic_fn=critic, render_fn=render_scene_plan,
        on_event=lambda node, payload: events.append((node, payload)),
    )
    base.update(overrides)
    return G.PlanGraphDeps(**base), events


def test_success():
    print("\n[1] 成功链路与事件顺序")
    deps, events = _deps()
    graph = G.build_plan_graph(deps)
    result = G.run_plan_graph(graph, "杭州两日游", "系统提示", {"days": 1})
    nodes = [node for node, _ in events]
    check("节点事件齐全", nodes[:3] == ["planner", "draft", "validate"] and
          nodes[-2:] == ["critic", "finalize"], nodes)
    check("成功元数据 passed", result["meta"]["passed"] is True, result["meta"])
    check("渲染十一章", "**十一、最终地图路线**" in result["reply"], result["reply"][-100:])
    check("结构化计划随元数据返回", isinstance(result["meta"].get("plan_json"), dict) and
          result["meta"]["plan_json"]["map_route"] == ["西湖", "龙井村"])
    check("节点耗时汇总", set(result["meta"]["node_timings"]) >=
          {"planner", "draft", "validate", "critic", "finalize"}, result["meta"]["node_timings"])
    check("规则版本随结果下发", result["meta"]["rules_version"] == G.plan_rules.RULES_VERSION)


def test_checklist():
    print("\n[2] 检查清单清洗与覆盖")
    checklist = G.normalize_checklist({"items": [
        {"rule_id": "R-DAILY", "requirement": "逐日可执行",
         "keywords": ["西湖", "西湖", "灵隐寺", "A", "B", "C"]},
        {"rule_id": "R-NOT-EXIST", "requirement": "伪造规则"},
        "bad-entry",
    ]})
    check("未知规则被丢弃", len(checklist["items"]) == 1, checklist)
    check("关键词去重并限量", checklist["items"][0]["keywords"] == ["西湖", "灵隐寺", "A", "B", "C"],
          checklist["items"][0]["keywords"])
    check("来源标记 llm", checklist["source"] == "llm")

    empty = G.normalize_checklist({"items": []})
    check("空清单标记 empty", empty == {"items": [], "source": "empty"})

    fallback = G.fallback_checklist({"plan_skeleton": {"schedule": [{"theme": "第1天 · 抵达"}]}})
    check("确定性清单含规则", any(item["rule_id"] == "R-DAILY" for item in fallback["items"]))
    check("确定性清单含骨架主题", any("抵达" in item["requirement"] for item in fallback["items"]))

    coverage = G.checklist_coverage(_plan(), {"items": [
        {"rule_id": "R-DAILY", "keywords": ["西湖"]},
        {"rule_id": "R-SENIOR", "keywords": ["午休时间"]},
    ]})
    check("覆盖命中", coverage["covered"] == ["R-DAILY"], coverage)
    check("未覆盖可见", coverage["uncovered"] and coverage["uncovered"][0].startswith("R-SENIOR"),
          coverage)


def test_repair_loop():
    print("\n[3] 硬校验失败回炉一次后通过")
    deps, events = _deps()
    calls = {"validate": 0}

    def flaky_validate(plan, ctx):
        calls["validate"] += 1
        if calls["validate"] == 1:
            return {"status": "failed", "errors": ["day1.item1.ticket_source_missing"]}
        return {"status": "passed", "errors": []}

    deps.validate_fn = flaky_validate
    graph = G.build_plan_graph(deps)
    result = G.run_plan_graph(graph, "杭州两日游", "系统提示", {"days": 1})
    nodes = [node for node, _ in events]
    check("出现 repair 节点", nodes.count("repair") == 1, nodes)
    check("回炉后通过", result["meta"]["passed"] is True and result["meta"]["revisions"] == 1,
          result["meta"])
    check("修复反馈进入事件", any(payload.get("feedback") for node, payload in events
                                if node == "repair"))


def test_forced_failure():
    print("\n[4] 回炉超限与审校拒绝")
    deps, _ = _deps(critic_fn=lambda state: {"pass": False, "failed_checks": ["R-BUDGET"],
                                             "feedback": "预算区间缺失"},
                    max_revisions=0)
    graph = G.build_plan_graph(deps)
    result = G.run_plan_graph(graph, "杭州两日游", "")
    check("无回炉预算时审校拒绝不放行", result["meta"]["passed"] is False)
    check("失败原因可查", result["meta"]["failure_reason"] == "critic_rejected",
          result["meta"]["failure_reason"])

    advisory_deps, _ = _deps(critic_fn=lambda state: {"pass": False, "failed_checks": ["R-BUDGET"],
                                                      "feedback": "预算区间缺失"})
    advisory = G.run_plan_graph(G.build_plan_graph(advisory_deps), "杭州两日游", "")
    check("有回炉预算时审校改为建议", advisory["meta"]["passed"] is True and
          advisory["meta"]["critic_advisory"] is True, advisory["meta"])
    check("建议不触发兜底", advisory["meta"]["failure_reason"] == "", advisory["meta"]["failure_reason"])

    deps2, _ = _deps(validate_fn=lambda plan, ctx: {"status": "failed",
                                                    "errors": ["days_mismatch:第2天"]})
    graph2 = G.build_plan_graph(deps2)
    result2 = G.run_plan_graph(graph2, "杭州两日游", "")
    check("硬错误超限失败原因", result2["meta"]["failure_reason"] == "constraint_validation",
          result2["meta"]["failure_reason"])
    check("硬错误不放行", result2["meta"]["passed"] is False)


def test_cancel_and_planner_fallback():
    print("\n[5] 取消与 planner 降级")
    cancel = threading.Event()
    cancel.set()
    deps, events = _deps(cancel_event=cancel)
    graph = G.build_plan_graph(deps)
    try:
        G.run_plan_graph(graph, "杭州两日游", "")
    except G.PlanCancelled:
        check("取消抛 PlanCancelled", True)
    else:
        check("取消抛 PlanCancelled", False, "没有抛出")
    check("取消后未进入 draft", not any(node == "draft" for node, _ in events), events)

    def broken_planner(state):
        raise RuntimeError("planner down")

    deps2, _ = _deps(planner_fn=broken_planner)
    graph2 = G.build_plan_graph(deps2)
    result = G.run_plan_graph(graph2, "杭州两日游", "")
    check("planner 失败回退确定性清单", result["meta"]["checklist"]["source"] == "fallback",
          result["meta"]["checklist"])
    check("planner 失败仍能产出", result["meta"]["passed"] is True)


def test_checkpointer():
    print("\n[6] checkpointer 状态保存")
    try:
        from langgraph.checkpoint.memory import MemorySaver
    except Exception as exc:  # noqa: BLE001
        check("MemorySaver 可用", False, exc)
        return
    deps, _ = _deps()
    deps.plan_to_payload = lambda plan: plan.model_dump(mode="json")
    deps.plan_from_payload = ScenePlan.model_validate
    graph = G.build_plan_graph(deps, checkpointer=MemorySaver())
    result = G.run_plan_graph(graph, "杭州两日游", "", thread_id="plan-test-1")
    check("带 checkpointer 可运行", result["meta"]["passed"] is True, result["meta"])
    try:
        snapshot = graph.get_state({"configurable": {"thread_id": "plan-test-1"}})
        values = getattr(snapshot, "values", {}) or {}
        check("可按 thread_id 读取状态", bool(values.get("meta")), list(values)[:6])
    except Exception as exc:  # noqa: BLE001
        check("可按 thread_id 读取状态", False, exc)


def test_critic_quality_repair():
    print("\n[7] critic 质量问题触发一次修复")
    draft_calls = []

    def draft(state):
        draft_calls.append(1)
        return {"plan": _plan(), "report": {"status": "passed", "errors": []}}

    def critic_fail(state):
        return {"pass": False, "failed_checks": ["day1.generic_dining"],
                "feedback": "餐饮名称泛化，请具体化",
                "repair_scope": {"days": [2], "sections": [8]}}

    deps, events = _deps(draft_fn=draft, critic_fn=critic_fail)
    result = G.run_plan_graph(G.build_plan_graph(deps), "杭州一日游", "")
    nodes = [node for node, _ in events]
    repair_events = [payload for node, payload in events if node == "repair"]
    scope = (repair_events[-1].get("scope") if repair_events else {}) or {}
    check("critic 失败触发 repair", "repair" in nodes, nodes)
    check("结构化 scope 与失败码 scope 合并", scope.get("days") == [1, 2] and
          scope.get("sections") == [8], scope)
    check("质量问题只重写一次", len(draft_calls) == 2, draft_calls)
    check("质量修复后仍失败进入 advisory", result["meta"].get("critic_advisory") is True,
          result["meta"].get("critic_advisory"))


def test_repair_falls_back_to_last_valid():
    print("\n[8] 修复失败回退到最近一次有效计划")
    calls = []

    def draft(state):
        calls.append(1)
        return {"plan": _plan(), "report": {"status": "passed", "errors": []}}

    def validate(plan, ctx):
        if len(calls) >= 2:
            return {"status": "failed", "errors": ["day1.item1.test"], "warnings": []}
        return {"status": "passed", "errors": [], "warnings": []}

    def critic_fail(state):
        return {"pass": False, "failed_checks": ["day1.generic_dining"], "feedback": "请修复"}

    deps, _ = _deps(draft_fn=draft, validate_fn=validate, critic_fn=critic_fail)
    result = G.run_plan_graph(G.build_plan_graph(deps), "杭州一日游", "")
    check("修复失败不退回 legacy", result["meta"]["passed"] is True, result["meta"])
    check("标记 repair_reverted", result["meta"].get("repair_reverted") is True, result["meta"])


def main():
    print("=" * 60)
    print("规划主图测试")
    print("=" * 60)
    test_success()
    test_checklist()
    test_repair_loop()
    test_forced_failure()
    test_cancel_and_planner_fallback()
    test_checkpointer()
    test_critic_quality_repair()
    test_repair_falls_back_to_last_valid()
    print("\n" + "=" * 60)
    print(f"结果：{_PASS} 通过 / {_FAIL} 失败")
    print("=" * 60)
    print(f"{_PASS} passed / {_FAIL} failed")
    return 0 if not _FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
