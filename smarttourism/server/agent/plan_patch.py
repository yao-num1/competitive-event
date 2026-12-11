# -*- coding: utf-8 -*-
"""
SmartTourism · 结构化行程修改（Plan Patch）
=============================================
现状：前端「修改计划」会把一句意见回传给 `/api/plan`，整条深链路（planner→executor→
critic）重跑一遍，用户改一个预算档也要等 1-3 分钟，token 成本与一次全新生成相同。

本模块提供确定性修改：前端（或对话动作）把修改意图转成结构化操作，服务端直接改
`ScenePlan` → 重新渲染，**不调用模型**。只有「语义修改」才退回 LLM 路径。

安全边界：
  - 任何操作都在深拷贝上执行，拒绝是逐条的，成功项保留；
  - 修改后必须通过结构校验（天数连续、每日 1-5 项、路线 2-9 个真实地点）；
  - 与修改前的硬校验错误集对比，**只拒绝「这次修改新引入的硬错误」**，
    不因为原方案本来就有待核实项而整单拒绝。
"""

from __future__ import annotations

import copy
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from agent.deep_plan import ScenePlan, ExecutionItem, TransportLeg

# 预算档位缩放的参考因子（相对当前区间，不重算行业基准）
BUDGET_TIER_FACTORS: Dict[str, float] = {
    "经济": 0.65, "经济型": 0.65,
    "中等": 1.0, "舒适": 1.0, "舒适型": 1.0,
    "豪华": 1.9, "豪华型": 1.9, "高客单": 1.9,
}

MAX_ITEMS_PER_DAY = 5
MIN_ITEMS_PER_DAY = 1
MAX_DAYS = 10


class PatchError(ValueError):
    """单个操作被拒绝；code 用于前端/日志定位，不影响其它操作继续。"""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


def _as_plan(plan: Any) -> ScenePlan:
    if isinstance(plan, ScenePlan):
        return plan.model_copy(deep=True)
    return ScenePlan.model_validate(plan)


def _day_plan(plan: ScenePlan, day: Any):
    try:
        day_number = int(day)
    except (TypeError, ValueError):
        raise PatchError("patch_day_invalid", f"day={day!r}")
    for daily in plan.daily_plans:
        if daily.day == day_number:
            return daily
    raise PatchError("patch_day_out_of_range", f"day={day_number}")


def _item_payload(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise PatchError("patch_invalid_item", "item 必须是对象")
    return raw


def _validate_structure(plan: ScenePlan) -> List[str]:
    errors: List[str] = []
    days = sorted(daily.day for daily in plan.daily_plans)
    if days != list(range(1, len(days) + 1)):
        errors.append(f"patch_days_gap:{days}")
    if len(plan.daily_plans) > MAX_DAYS:
        errors.append(f"patch_too_many_days:{len(plan.daily_plans)}")
    for daily in plan.daily_plans:
        if not MIN_ITEMS_PER_DAY <= len(daily.items) <= MAX_ITEMS_PER_DAY:
            errors.append(f"patch_items_count:day{daily.day}={len(daily.items)}")
    if not 2 <= len(plan.map_route) <= 9:
        errors.append(f"patch_route_count:{len(plan.map_route)}")
    names = {item.name for daily in plan.daily_plans for item in daily.items}
    for point in plan.map_route:
        if point not in names:
            errors.append(f"patch_route_missing:{point}")
    return errors


def _existing_errors(plan: ScenePlan, ctx: Dict[str, Any]) -> set:
    """修改前的硬错误集（用于区分「原有问题」与「本次新引入」）。"""
    try:
        from agent.deep_plan import validate_executability
        report = validate_executability(plan, ctx or {})
        return set(report.get("errors") or [])
    except Exception:  # noqa: BLE001 — 校验器异常时不阻断修改，只做结构校验
        return set()


def _apply_one(plan: ScenePlan, op: Dict[str, Any], ctx: Dict[str, Any]) -> Tuple[str, str]:
    """执行单个操作，返回 (op_name, 说明)；失败抛 PatchError。"""
    name = str(op.get("op") or "").strip()
    if not name:
        raise PatchError("patch_unknown_op", "缺少 op")

    if name == "set_theme":
        daily = _day_plan(plan, op.get("day"))
        theme = str(op.get("theme") or "").strip()
        if not theme:
            raise PatchError("patch_invalid_theme", "theme 不能为空")
        daily.theme = theme[:40]
        return name, f"day{daily.day} 主题改为 {daily.theme}"

    if name == "set_support":
        daily = _day_plan(plan, op.get("day"))
        text = str(op.get("text") or "").strip()
        daily.special_support = text[:600]
        return name, f"day{daily.day} 特殊支持已更新"

    if name == "set_budget":
        daily = _day_plan(plan, op.get("day"))
        try:
            cost_min = float(op.get("cost_min", daily.cost_min))
            cost_max = float(op.get("cost_max", daily.cost_max))
        except (TypeError, ValueError):
            raise PatchError("patch_invalid_budget", "cost_min/cost_max 必须是数字")
        if cost_min < 0 or cost_max < cost_min:
            raise PatchError("patch_invalid_budget", f"{cost_min}-{cost_max}")
        daily.cost_min, daily.cost_max = cost_min, cost_max
        note = str(op.get("cost_note") or "").strip()
        if note:
            daily.cost_note = note[:120]
        return name, f"day{daily.day} 预算改为 {cost_min:g}-{cost_max:g}"

    if name == "set_budget_tier":
        tier = str(op.get("tier") or "").strip()
        factor = BUDGET_TIER_FACTORS.get(tier)
        if factor is None:
            raise PatchError("patch_unknown_tier", tier)
        for daily in plan.daily_plans:
            daily.cost_min = round(daily.cost_min * factor, 1)
            daily.cost_max = round(daily.cost_max * factor, 1)
            daily.cost_note = f"按{tier}档重算的参考区间（来源：AI推断）"
        return name, f"全程预算按{tier}档缩放 ×{factor}"

    if name == "add_item":
        daily = _day_plan(plan, op.get("day"))
        if len(daily.items) >= MAX_ITEMS_PER_DAY:
            raise PatchError("patch_items_overflow", f"day{daily.day}")
        item = ExecutionItem.model_validate(_item_payload(op.get("item")))
        index = op.get("index")
        if index is None:
            daily.items.append(item)
            position = len(daily.items)
        else:
            try:
                position = int(index)
            except (TypeError, ValueError):
                raise PatchError("patch_index_invalid", f"index={index!r}")
            if not 0 <= position <= len(daily.items):
                raise PatchError("patch_index_out_of_range", f"index={position}")
            daily.items.insert(position, item)
        _sync_legs(daily)
        _repair_route(plan)
        return name, f"day{daily.day} 新增 {item.name}（第{position + 1}项）"

    if name == "remove_item":
        daily = _day_plan(plan, op.get("day"))
        index = int(op.get("index", -1))
        if len(daily.items) <= MIN_ITEMS_PER_DAY:
            raise PatchError("patch_day_empty", f"day{daily.day} 至少保留一项活动")
        if not 0 <= index < len(daily.items):
            raise PatchError("patch_index_out_of_range", f"index={index}")
        removed = daily.items.pop(index)
        _sync_legs(daily)
        _repair_route(plan)
        return name, f"day{daily.day} 移除 {removed.name}"

    if name == "replace_item":
        daily = _day_plan(plan, op.get("day"))
        index = int(op.get("index", -1))
        if not 0 <= index < len(daily.items):
            raise PatchError("patch_index_out_of_range", f"index={index}")
        item = ExecutionItem.model_validate(_item_payload(op.get("item")))
        old = daily.items[index]
        daily.items[index] = item
        _sync_legs(daily)
        _repair_route(plan)
        return name, f"day{daily.day} 用 {item.name} 替换 {old.name}"

    if name == "move_item":
        from_daily = _day_plan(plan, op.get("from_day", op.get("day")))
        to_daily = _day_plan(plan, op.get("to_day"))
        index = int(op.get("index", -1))
        if not 0 <= index < len(from_daily.items):
            raise PatchError("patch_index_out_of_range", f"index={index}")
        if from_daily.day == to_daily.day:
            item = from_daily.items.pop(index)
            target = int(op.get("to_index", len(from_daily.items)))
            from_daily.items.insert(max(0, min(target, len(from_daily.items))), item)
            _sync_legs(from_daily)
            _repair_route(plan)
            return name, f"day{from_daily.day} 内部调整 {item.name}"
        if len(to_daily.items) >= MAX_ITEMS_PER_DAY:
            raise PatchError("patch_items_overflow", f"day{to_daily.day}")
        if len(from_daily.items) <= MIN_ITEMS_PER_DAY:
            raise PatchError("patch_day_empty", f"day{from_daily.day} 至少保留一项活动")
        item = from_daily.items.pop(index)
        to_daily.items.append(item)
        _sync_legs(from_daily)
        _sync_legs(to_daily)
        _repair_route(plan)
        return name, f"{item.name} 从 day{from_daily.day} 移到 day{to_daily.day}"

    if name == "set_map_route":
        points = op.get("points")
        if not isinstance(points, (list, tuple)):
            raise PatchError("patch_route_invalid", "points 必须是数组")
        cleaned = [re.sub(r"\s+", " ", str(point)).strip() for point in points if str(point).strip()]
        plan.map_route = cleaned[:9]
        return name, f"地图路线改为 {len(plan.map_route)} 个点"

    if name == "delete_day":
        daily = _day_plan(plan, op.get("day"))
        if len(plan.daily_plans) <= 1:
            raise PatchError("patch_last_day", "至少保留一天")
        plan.daily_plans = [item for item in plan.daily_plans if item.day != daily.day]
        for item in plan.daily_plans:
            if item.day > daily.day:
                item.day -= 1
        plan.daily_plans.sort(key=lambda item: item.day)
        ctx["days"] = len(plan.daily_plans)
        _repair_route(plan)
        return name, f"删除原 day{daily.day}，行程改为 {len(plan.daily_plans)} 天"

    raise PatchError("patch_unknown_op", name)


def _repair_route(plan: ScenePlan) -> None:
    """活动变动后自动修补地图路线：保留仍存在的点，不足 2 个时按行程顺序补齐。

    不做路线优化（那是 planner 的职责），只保证「路线点必须来自活动名」这条硬约束
    不会因为一次普通的增删改就把整批修改判失败。
    """
    names: List[str] = []
    for daily in plan.daily_plans:
        for item in daily.items:
            if item.name not in names:
                names.append(item.name)
    kept: List[str] = []
    for point in plan.map_route:
        if point in names and point not in kept:
            kept.append(point)
    for name in names:
        if len(kept) >= 2:
            break
        if name not in kept:
            kept.append(name)
    if len(kept) < 2:
        return
    plan.map_route = kept[:9]


def _sync_legs(daily: Any) -> None:
    """活动增删后重建交通段：保留仍相邻的段，缺失的补 estimated 待核实段。"""
    old_legs = {(_leg_get(leg, "origin"), _leg_get(leg, "destination")): leg
                for leg in (daily.transport_legs or [])}
    new_legs = []
    for first, second in zip(daily.items, daily.items[1:]):
        existing = old_legs.get((first.name, second.name))
        if existing is not None:
            new_legs.append(existing)
            continue
        new_legs.append(TransportLeg(
            origin=first.name, destination=second.name,
            mode="待确认", duration_min=None,
            duration_status="unknown", cost_hint="暂未核实",
            source="修改后待核实",
        ))
    daily.transport_legs = new_legs


def _leg_get(leg: Any, key: str) -> Any:
    return leg.get(key) if isinstance(leg, dict) else getattr(leg, key, "")


def apply_patch(plan: Any, ops: Sequence[Any], ctx: Dict[str, Any] = None) -> Dict[str, Any]:
    """应用一组修改操作。

    Returns:
        {
          ok, plan (ScenePlan|None), days, applied: [str], rejected: [{index, op, code, detail}],
          errors: [新引入的硬错误], report: 修改后校验报告
        }
    """
    ctx = dict(ctx or {})
    original = _as_plan(plan)
    working = original.model_copy(deep=True)
    before_errors = _existing_errors(original, ctx)

    applied: List[str] = []
    rejected: List[Dict[str, Any]] = []
    for index, raw_op in enumerate(list(ops or [])):
        if not isinstance(raw_op, dict):
            rejected.append({"index": index, "op": "", "code": "patch_invalid_op",
                             "detail": "操作必须是对象"})
            continue
        try:
            name, detail = _apply_one(working, raw_op, ctx)
            applied.append(detail)
        except PatchError as exc:
            rejected.append({"index": index, "op": str(raw_op.get("op") or ""),
                             "code": exc.code, "detail": exc.detail})
        except Exception as exc:  # noqa: BLE001 — 单条操作异常不能拖垮整批
            rejected.append({"index": index, "op": str(raw_op.get("op") or ""),
                             "code": "patch_apply_failed", "detail": str(exc)[:200]})

    structure_errors = _validate_structure(working)
    new_errors: List[str] = list(structure_errors)
    report: Dict[str, Any] = {}
    if not structure_errors:
        try:
            from agent.deep_plan import validate_executability
            report = validate_executability(working, ctx)
            new_errors.extend(error for error in (report.get("errors") or [])
                              if error not in before_errors)
        except Exception as exc:  # noqa: BLE001
            report = {"status": "degraded", "errors": [], "warnings": [f"patch_validation_failed:{exc}"]}

    # ok 表示「整批操作都成功且没有引入新硬错误」；有拒绝项时为 False，
    # 但仍把未引入新错误的 plan 返回，调用方可选择接受部分结果或丢弃。
    ok = bool(applied) and not rejected and not new_errors
    return {
        "ok": ok,
        "plan": working if not new_errors else None,
        "days": len(working.daily_plans),
        "applied": applied,
        "rejected": rejected,
        "errors": new_errors,
        "pre_existing_errors": sorted(before_errors),
        "report": report,
    }


def parse_ops(payload: Any) -> List[Dict[str, Any]]:
    """兼容三种入参：数组 / {"ops": [...]} / 单个操作对象。"""
    if payload is None:
        return []
    if isinstance(payload, dict):
        if "ops" in payload:
            ops = payload.get("ops")
            return list(ops) if isinstance(ops, (list, tuple)) else []
        return [payload]
    if isinstance(payload, (list, tuple)):
        return [op for op in payload if isinstance(op, dict)]
    return []


__all__ = ["apply_patch", "parse_ops", "PatchError", "BUDGET_TIER_FACTORS"]
