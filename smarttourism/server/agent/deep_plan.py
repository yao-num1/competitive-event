# -*- coding: utf-8 -*-
"""复杂行程的规划-结构化执行-审校链路。"""

from __future__ import annotations

import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from agent import plan_rules
from agent.guardrails import GuardrailPipeline
from agent.structured_output import generate_structured

logger = logging.getLogger("agent.deep_plan")


# 章节结构从规则目录取（唯一事实源），保留同名导出兼容既有调用方/测试。
SECTION_NUMERALS = plan_rules.SECTION_NUMERALS
SECTION_TITLES = plan_rules.SECTION_TITLES


class RepairRejected(RuntimeError):
    """定向修复候选不满足预算等硬约束，保留原有效计划。"""


class DeepPlanError(RuntimeError):
    """深度规划未达到可发布条件，调用方可安全回退到原规划链路。"""

    def __init__(self, message: str, code: str = "deep_plan_failed", details: Dict[str, Any] = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


class PlanChecklistItem(BaseModel):
    """规划 Agent 的一条可核对要求；规则 id 限定在规则目录内。"""

    rule_id: str = Field(..., min_length=2)
    requirement: str = Field("", max_length=200)
    keywords: List[str] = Field(default_factory=list, max_length=5)


class PlanChecklist(BaseModel):
    """规划检查清单；空清单由调用方回退到确定性清单。"""

    items: List[PlanChecklistItem] = Field(default_factory=list, max_length=12)


class PlanSection(BaseModel):
    """一个正文章节；章节顺序和标题由渲染器固定，避免模型漏改编号。"""

    items: List[str] = Field(..., min_length=1, description="本章节的完整内容要点")

    @field_validator("items")
    @classmethod
    def clean_items(cls, value: List[str]) -> List[str]:
        cleaned = [str(item).strip() for item in value if str(item).strip()]
        if not cleaned:
            raise ValueError("章节内容不能为空")
        return cleaned


class FactValue(BaseModel):
    """动态事实的三态表达；unknown 只能写暂未核实，不能伪装成精确结论。"""

    value: str = "暂未核实"
    status: Literal["verified", "estimated", "unknown"] = "unknown"
    source: str = ""


class ExecutionItem(BaseModel):
    """一个可执行活动；计划时间与场所开放时间是两类信息，不得混用。"""

    name: str = Field(..., min_length=1)
    category: str = "景点"
    planned_start: str = Field(..., description="计划开始时间 HH:MM，不代表场所已开放")
    planned_end: str = Field(..., description="计划结束时间 HH:MM")
    visit_duration_min: int = Field(..., ge=15, le=720)
    ticket: FactValue = Field(default_factory=FactValue)
    opening: FactValue = Field(default_factory=FactValue)
    reservation: FactValue = Field(default_factory=FactValue)
    session: FactValue = Field(default_factory=FactValue)
    accessibility: str = ""
    backup: str = ""


class TransportLeg(BaseModel):
    """两个活动之间的一段移动，而不是只在末尾串联地图点。"""

    origin: str = Field(..., min_length=1)
    destination: str = Field(..., min_length=1)
    mode: str = Field(..., min_length=1)
    duration_min: Optional[int] = Field(None, ge=1, le=720)
    duration_status: Literal["verified", "estimated", "unknown"] = "estimated"
    cost_hint: str = "暂未核实"
    source: str = "AI推断"


class DailyPlan(BaseModel):
    day: int = Field(..., ge=1, le=10)
    date: str = "待确认"
    theme: str = ""
    items: List[ExecutionItem] = Field(..., min_length=1, max_length=5)
    transport_legs: List[TransportLeg] = Field(default_factory=list)
    special_support: str = ""
    cost_min: float = Field(0, ge=0)
    cost_max: float = Field(0, ge=0)
    cost_note: str = "暂未核实"


class ScenePlan(BaseModel):
    """十章正文、逐日执行对象和地图路线，对应原规划接口的十一章节。"""

    sections: List[PlanSection] = Field(
        ..., min_length=10, max_length=10,
        description="依次是画像、数据来源、总览、每日安排摘要、偏好平衡、消费转化、文创、三档预算、替代路线、方案优势",
    )
    daily_plans: List[DailyPlan] = Field(..., min_length=1, max_length=10)
    map_route: List[str] = Field(..., min_length=2, max_length=9, description="从 daily_plans 活动名中选 2-9 个地点")

    @field_validator("map_route")
    @classmethod
    def clean_route(cls, value: List[str]) -> List[str]:
        cleaned = []
        for item in value:
            point = re.sub(r"\s+", " ", str(item)).strip(" \t\r\n→-—")
            point = re.sub(r"[（(][^）)]*[）)]", "", point).strip()
            if point:
                cleaned.append(point)
        if not 2 <= len(cleaned) <= 9:
            raise ValueError("地图路线必须包含 2-9 个非空地名")
        return cleaned


class DailyPlanBatch(BaseModel):
    """分段生成：一次只输出若干天的逐日执行计划，避免单次 tool_call 过长被截断。"""

    daily_plans: List[DailyPlan] = Field(..., min_length=1, max_length=4)


class PlanSections(BaseModel):
    """十章正文单独生成，与逐日计划解耦。"""

    sections: List[PlanSection] = Field(
        ..., min_length=10, max_length=10,
        description="依次是画像、数据来源、总览、每日安排摘要、偏好平衡、消费转化、文创、三档预算、替代路线、方案优势",
    )


def _as_list(value: Any) -> List[str]:
    if value is None:
        return []
    items = value if isinstance(value, (list, tuple, set)) else re.split(r"[,，、\n]+", str(value))
    return [str(item).strip() for item in items if str(item).strip()]


def should_use_deep_plan(data: Dict[str, Any]) -> bool:
    """只把多日、修改或多约束行程升级到多 Agent，普通规划仍走单模型。"""
    if str(data.get("revision_request") or "").strip():
        return True
    try:
        days = int(data.get("days") or 3)
    except (TypeError, ValueError):
        days = 3
    if days >= 4:
        return True
    # 银发/轮椅等高风险场景，即使天数少也升级：legacy 正则校验弱于结构化硬校验。
    high_risk = " ".join(str(data.get(key) or "") for key in
                         ("special_needs", "scenario", "travelers", "companion_preferences"))
    if re.search(r"老人|银发|高龄|轮椅|无障碍|行动不便|残障", high_risk):
        return True
    complexity_signals = (
        bool(str(data.get("companion_preferences") or "").strip()),
        bool(str(data.get("special_needs") or "").strip()),
        len(_as_list(data.get("personas"))) >= 2,
        len(_as_list(data.get("tags"))) >= 3,
    )
    return sum(1 for hit in complexity_signals if hit) >= 2


def _clock_minutes(value: str) -> Optional[int]:
    match = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", str(value or "").strip())
    return int(match.group(1)) * 60 + int(match.group(2)) if match else None


def _fact_available(data: Dict[str, Any], category: str) -> Optional[str]:
    sources = (data or {}).get("real_data_sources") or {}
    key = "hotel" if any(word in category for word in ("酒店", "住宿", "民宿")) else "ticket"
    status = (sources.get(key) or {}).get("status")
    return str(status) if status else None


def _validate_fact(path: str, fact: FactValue, available: Optional[str],
                   errors: List[str], warnings: List[str]) -> None:
    value = str(fact.value or "").strip()
    source = str(fact.source or "").strip()
    if value in ("不适用", "无需"):
        return
    if fact.status == "unknown":
        warnings.append(f"{path}_unknown")
        if not any(word in value for word in ("暂未核实", "待确认")):
            errors.append(f"{path}_unknown_precise_value")
        return
    if not value:
        errors.append(f"{path}_missing")
        return
    if not source:
        errors.append(f"{path}_source_missing")
    elif fact.status == "verified" and "AI推断" in source:
        errors.append(f"{path}_unverified_precise_claim")
    elif fact.status == "verified" and available in ("timeout", "unavailable"):
        errors.append(f"{path}_source_unavailable")
    if fact.status == "verified" and available in ("cache", "stale"):
        warnings.append(f"{path}_{available}")


_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _num_people(data: Dict[str, Any]) -> Optional[int]:
    for key in ("num_people", "people", "travelers_count"):
        try:
            value = int(data.get(key))
            if value > 0:
                return value
        except (TypeError, ValueError):
            pass
    text = " ".join(str(data.get(k) or "") for k in
                    ("travelers", "special_needs", "companion_preferences"))
    match = re.search(r"([0-9]+|[一二两三四五六七八九十])\s*(?:人|位)", text)
    if not match:
        return None
    raw = match.group(1)
    return int(raw) if raw.isdigit() else _CN_NUM.get(raw)


def _budget_context(data: Dict[str, Any]) -> Dict[str, Any]:
    """解析人均/总价预算，返回总预算上限与人均信息。"""
    data = data or {}
    people = _num_people(data)
    for key in ("total_budget", "budget_max"):
        try:
            if data.get(key) not in (None, ""):
                return {"limit": float(data[key]), "per_person": None,
                        "num_people": people, "source": key}
        except (TypeError, ValueError):
            pass

    text = " ".join(str(data.get(k) or "") for k in
                    ("budget", "special_needs", "scenario", "companion_preferences"))
    per_match = re.search(r"(?:人均|每人|平均每人)[^0-9]{0,8}(\d+(?:\.\d+)?)", text)
    if not per_match:
        per_match = re.search(r"(\d+(?:\.\d+)?)\s*元?\s*/\s*人", text)
    if per_match:
        per_person = float(per_match.group(1))
        limit = per_person * people if people else None
        return {"limit": limit, "per_person": per_person,
                "num_people": people, "source": "per_person"}

    match = re.search(r"(?:总预算|全程预算|预算总额|总花费|总价)[^0-9]{0,10}(\d+(?:\.\d+)?)", text)
    if match:
        return {"limit": float(match.group(1)), "per_person": None,
                "num_people": people, "source": "total_text"}
    return {"limit": None, "per_person": None, "num_people": people, "source": "unknown"}


def _lodging_estimate(data: Dict[str, Any]) -> Dict[str, Any]:
    """用飞猪酒店展示价估算住宿区间；只做透明提示，不直接改写预算硬校验。"""
    hotels = data.get("hotel_options") or []
    prices = []
    for hotel in hotels:
        match = re.search(r"(\d+(?:\.\d+)?)", str((hotel or {}).get("price") or ""))
        if match:
            prices.append(float(match.group(1)))
    if not prices:
        return {}
    try:
        days = max(1, min(int(data.get("days") or 3), 10))
    except (TypeError, ValueError):
        days = 3
    people = _num_people(data) or 2
    rooms = max(1, (people + 1) // 2)
    nights = max(1, days - 1)
    return {
        "min": min(prices) * rooms * nights,
        "max": max(prices) * rooms * nights,
        "rooms": rooms,
        "nights": nights,
    }


def _budget_limit(data: Dict[str, Any]) -> Optional[float]:
    return _budget_context(data).get("limit")


def _route_poi_key(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text or re.search(r"待确认|待发现", text):
        return ""
    return re.sub(r"[\s（）()【】\[\]·,，。；;：:]", "", text)


def _senior_sentences(text: Any) -> List[str]:
    return [part.strip() for part in re.split(r"[。\n]", str(text or "")) if part.strip()]


def _has_senior_rest_plan(text: Any) -> bool:
    for sentence in _senior_sentences(text):
        if (re.search(r"午休|午后休息", sentence)
                and re.search(r"(?:[01]?\d|2[0-3])[:：][0-5]\d", sentence)
                and re.search(r"酒店|茶室|茶楼|休息区|长椅|游客中心|地点(?:待确认|暂未核实)", sentence)):
            return True
    return False


def _has_senior_walking_plan(text: Any) -> bool:
    for sentence in _senior_sentences(text):
        if not re.search(r"步行|走路|爬坡", sentence):
            continue
        if (re.search(r"\d+(?:\.\d+)?\s*(?:分钟|米|公里|千米)", sentence)
                or re.search(r"观光车|电瓶车|游船|打车|网约车|景区接驳|索道", sentence)):
            return True
    return False


def _has_senior_accessibility(text: Any) -> bool:
    value = str(text or "").strip()
    normalized = re.sub(r"[\s，。；;：:]", "", value)
    if normalized == "安排午休和座椅休息优先电梯并减少连续步行":
        return False
    return bool(re.search(r"台阶|坡道|爬坡|平路|电梯|观光车|电瓶车|索道|无障碍卫生间|休息区|长椅", value))


def _has_senior_backup(text: Any) -> bool:
    value = str(text or "")
    return bool(re.search(r"体力不足.{0,20}(?:取消|改为|替代)|可撤|备选|替代方案", value))


def _senior_support_key(text: Any, names: Any = None) -> str:
    value = str(text or "")
    normalized_names = {str(name).strip() for name in (names or []) if str(name or "").strip()}
    for name in sorted(normalized_names, key=len, reverse=True):
        value = value.replace(name, "<地点>")
    value = re.sub(r"第\s*(?:\d+|[一二三四五六七八九十])\s*天", "<日期>", value)
    return re.sub(r"[\s，。；;：:]", "", value)


def _senior_hotel_rest_transport_status(text: Any) -> str:
    sentences = _senior_sentences(text)
    if not any(re.search(r"(?:回|返回)[^，。；\n]{0,30}酒店[^，。；\n]{0,20}午休", sentence)
               for sentence in sentences):
        return "not_required"
    saw_unknown = False
    for sentence in sentences:
        if not re.search(r"午休交通|酒店.{0,12}往返|往返.{0,12}酒店|酒店接驳|酒店.{0,12}车程", sentence):
            continue
        if re.search(r"暂未核实|待确认", sentence):
            saw_unknown = True
        if (re.search(r"打车|网约车|公交|地铁|接驳|步行", sentence)
                and re.search(r"\d+(?:\.\d+)?\s*(?:分钟|小时)", sentence)
                and "已核实" in sentence
                and not re.search(r"AI推断|预估|估算", sentence)):
            return "verified"
    return "unknown" if saw_unknown else "missing"


SENIOR_MAX_POIS_PER_DAY = 2
SENIOR_MAX_ITEM_MINUTES = 150
SENIOR_MAX_DAY_MINUTES = 300


def _senior_intensity_errors(prefix: str, poi_count: int, minutes: List[int]) -> List[str]:
    """银发场景的强度上限：景点数、单项时长与当日合计都必须可确定判断。"""
    errors = []
    if poi_count > SENIOR_MAX_POIS_PER_DAY:
        errors.append(f"{prefix}.senior_intensity_poi_count:{poi_count}")
    oversized = [value for value in minutes if value > SENIOR_MAX_ITEM_MINUTES]
    if oversized:
        errors.append(f"{prefix}.senior_intensity_item_duration:{max(oversized)}min")
    if sum(minutes) > SENIOR_MAX_DAY_MINUTES:
        errors.append(f"{prefix}.senior_intensity_day_duration:{sum(minutes)}min")
    return errors


def _has_meal_plan(text: Any) -> bool:
    value = str(text or "")
    return bool(re.search(r"午餐|正餐|餐饮安排|晚餐", value))


FREE_ACTIVITY_MARKERS = ("自由活动", "城市漫步", "休息日")


def _is_free_activity(item: ExecutionItem) -> bool:
    text = f"{item.category}{item.name}"
    return any(marker in text for marker in FREE_ACTIVITY_MARKERS)


def _free_day_support(day: int, data: Dict[str, Any]) -> str:
    """自由活动日也要满足特殊人群的可执行要求，且每天措辞不能完全模板化。"""
    special = plan_rules.effective_special_text(data)
    spots = ("酒店周边茶室", "附近商场休息区", "游客中心休息区")
    spot = spots[(max(1, int(day)) - 1) % len(spots)]
    parts = [
        f"自由活动日（第{day}天）不安排固定景点",
        f"12:30-14:00 在{spot}午休",
        "每段步行不超过15分钟，优先打车代步",
        "午餐就近选择清淡餐馆",
    ]
    if re.search(r"老人|银发|高龄", special):
        parts.append("体力不足时取消下午步行，改为茶室休息")
    if re.search(r"儿童|亲子", special):
        parts.append("儿童餐与防走失措施以现场确认为准")
    if "高温" in special:
        parts.append("避开午间户外，注意遮阴补水")
    if re.search(r"降雨|暴雨|持续降雨|强降雨", special):
        parts.append("备好雨具与防滑鞋，优先室内商场或茶馆")
    return "；".join(parts)


def enforce_capacity_free_days(plan: ScenePlan, data: Dict[str, Any] = None) -> ScenePlan:
    """候选景点不足以覆盖天数时，把多出的天确定性改为自由活动日。

    模型可能为了凑天数编一个不存在的景点；这里不跟它商量：直接替换为
    「城市漫步（自由活动）」，并重建地图路线，保证不会发布占位地名或跨天重复 POI。
    """
    data = data or {}
    free_days = [int(day) for day in (data.get("capacity_free_days") or [])
                 if str(day).isdigit()]
    if not free_days:
        return plan
    by_day = {daily.day: daily for daily in plan.daily_plans}
    for day in free_days:
        daily = by_day.get(day)
        if daily is None:
            continue
        if any(_is_free_activity(item) for item in daily.items):
            continue
        daily.items = [ExecutionItem(
            # 名字里不能出现「第N天」：legacy 校验器按「第N天」切块，会把它误当成新的一天。
            name=f"城市漫步·自由活动{'ABCDEFGHIJ'[(max(1, day) - 1) % 10]}",
            category="自由活动",
            planned_start="09:00",
            planned_end="11:00",
            visit_duration_min=120,
            ticket=FactValue(value="不适用", status="verified", source="行程安排"),
            opening=FactValue(value="不适用", status="verified", source="行程安排"),
            reservation=FactValue(value="不适用", status="verified", source="行程安排"),
            session=FactValue(value="不适用", status="verified", source="行程安排"),
            accessibility="优先选择有坡道、电梯与无障碍卫生间的商场或茶馆，具体以现场为准",
            backup="体力不足时取消步行，改为茶馆或休息区休息",
        )]
        daily.transport_legs = []
        daily.special_support = _free_day_support(day, data)
        daily.cost_min = 0
        daily.cost_max = 0
        daily.cost_note = "自由活动，费用以实际消费为准（暂未核实）"
    # 被替换掉的景点可能还留在地图路线里，按当前活动名重建，避免 map_route_mismatch。
    poi_names = [item.name for daily in plan.daily_plans for item in daily.items
                 if not _is_free_activity(item)]
    if len(poi_names) >= 2:
        plan.map_route = list(dict.fromkeys(poi_names))[:9]
    else:
        all_names = [item.name for daily in plan.daily_plans for item in daily.items]
        if len(all_names) >= 2:
            plan.map_route = list(dict.fromkeys(all_names))[:9]
    return plan


def _time_chain_snapshot(plan: ScenePlan) -> Dict[str, Any]:
    """代码计算时间链，供 critic 判断衔接，而不是让模型从正文猜重叠。"""
    days = []
    warnings = []
    for daily in sorted(plan.daily_plans, key=lambda item: item.day):
        items = []
        for index, item in enumerate(daily.items):
            start = _clock_minutes(item.planned_start)
            end = _clock_minutes(item.planned_end)
            items.append({
                "index": index,
                "name": item.name,
                "start": item.planned_start,
                "end": item.planned_end,
                "start_min": start,
                "end_min": end,
            })
            if start is not None and end is not None and end <= start:
                warnings.append(f"day{daily.day}.item{index + 1}.time_inverted")
        legs = []
        for index, leg in enumerate(daily.transport_legs or []):
            legs.append({
                "index": index,
                "mode": leg.mode,
                "duration_min": leg.duration_min,
                "duration_status": leg.duration_status,
                "source": leg.source,
            })
        gaps = []
        for index in range(1, len(items)):
            previous, current = items[index - 1], items[index]
            if previous.get("end_min") is None or current.get("start_min") is None:
                continue
            travel = (legs[index - 1].get("duration_min") if index - 1 < len(legs) else None) or 0
            gap = current["start_min"] - previous["end_min"]
            entry = {
                "after": previous["name"], "before": current["name"],
                "gap_min": gap, "travel_min": travel,
                "insufficient_transfer": gap < travel,
            }
            gaps.append(entry)
            if gap < travel:
                warnings.append(f"day{daily.day}.leg{index}.insufficient_transfer")
            elif gap >= 180:
                warnings.append(f"day{daily.day}.leg{index}.long_gap")
        days.append({"day": daily.day, "items": items, "legs": legs, "gaps": gaps})
    return {"days": days, "warnings": list(dict.fromkeys(warnings))}


def _time_chain_prompt(chain: Dict[str, Any]) -> str:
    lines = []
    for day in (chain or {}).get("days") or []:
        items = " | ".join(
            f"{item.get('start')}-{item.get('end')} {item.get('name')}"
            for item in day.get("items") or [])
        legs = " / ".join(
            f"{leg.get('mode')} {leg.get('duration_min')}m({leg.get('duration_status')})"
            for leg in day.get("legs") or [])
        gaps = " / ".join(
            f"{gap.get('after')}→{gap.get('before')} 空隙{gap.get('gap_min')}m 车程{gap.get('travel_min')}m"
            for gap in day.get("gaps") or [])
        lines.append(f"D{day.get('day')}: {items}"
                     + (f"; 交通: {legs}" if legs else "")
                     + (f"; 空隙: {gaps}" if gaps else ""))
    return "\n".join(lines)


def validate_executability(plan: ScenePlan, data: Dict[str, Any] = None) -> Dict[str, Any]:
    """返回 passed/degraded/failed 三态；unknown 是降级，绝不会算作完全通过。"""
    data = data or {}
    errors: List[str] = []
    warnings: List[str] = []
    try:
        expected_days = max(1, min(int(data.get("days") or len(plan.daily_plans)), 10))
    except (TypeError, ValueError):
        expected_days = len(plan.daily_plans)
    by_day = {item.day: item for item in plan.daily_plans}
    if len(by_day) != len(plan.daily_plans):
        errors.append("days_mismatch:重复天数")
    for day_number in range(1, expected_days + 1):
        if day_number not in by_day:
            errors.append(f"days_mismatch:第{day_number}天")
    for day_number in sorted(set(by_day) - set(range(1, expected_days + 1))):
        errors.append(f"days_mismatch:意外第{day_number}天")

    total_min = 0.0
    total_max = 0.0
    all_names = set()
    special = plan_rules.effective_special_text(data)
    needs_support = bool(re.search(r"老人|银发|高龄|儿童|亲子|轮椅|无障碍|行动不便|高温|暴雨|残障", special))
    wheelchair = bool(re.search(r"轮椅|无障碍|行动不便|残障", special))
    senior = bool(re.search(r"老人|银发|高龄", special))
    child = bool(re.search(r"儿童|亲子", special))
    heat = "高温" in special
    heavy_rain = bool(re.search(r"暴雨|持续降雨|强降雨|降雨", special))
    seen_pois: Dict[str, tuple] = {}
    senior_supports: Dict[str, int] = {}

    for day in sorted(by_day):
        daily = by_day[day]
        prefix = f"day{day}"
        all_names.update(item.name for item in daily.items)
        if needs_support and len(daily.special_support.strip()) < 4:
            errors.append(f"{prefix}.special_support_missing")
        if needs_support and not senior and "暂未核实" in daily.special_support:
            errors.append(f"{prefix}.special_support_missing")
        if child and not re.search(r"儿童|亲子|防走失", daily.special_support):
            errors.append(f"{prefix}.child_support_missing")
        if heat and not re.search(r"遮阴|补水|室内备选|避开午间|避开.*高温", daily.special_support):
            errors.append(f"{prefix}.heat_support_missing")
        if heavy_rain and not re.search(r"雨具|防滑|室内备选|避开积水", daily.special_support):
            errors.append(f"{prefix}.rain_support_missing")
        if senior:
            support = daily.special_support.strip()
            if not _has_senior_rest_plan(support):
                errors.append(f"{prefix}.senior_rest_plan_missing")
            if not _has_senior_walking_plan(support):
                errors.append(f"{prefix}.senior_walking_plan_missing")
            hotel_transport = _senior_hotel_rest_transport_status(support)
            if hotel_transport == "missing":
                errors.append(f"{prefix}.senior_hotel_rest_transport_missing")
            elif hotel_transport == "unknown":
                errors.append(f"{prefix}.senior_hotel_rest_transport_unverified")
            if not _has_meal_plan(support):
                errors.append(f"{prefix}.meal_missing")
            errors.extend(_senior_intensity_errors(
                prefix,
                len([item for item in daily.items if _is_poi_item(item)]),
                [item.visit_duration_min for item in daily.items if _is_poi_item(item)],
            ))
            candidate_hotel = str((data.get("candidate_pois") or {}).get("hotel") or "")
            support_names = [item.name for item in daily.items] + [candidate_hotel]
            support_key = _senior_support_key(support, support_names)
            if support_key in senior_supports:
                errors.append(f"{prefix}.senior_support_template")
            elif support_key:
                senior_supports[support_key] = day
        if wheelchair:
            for index, item in enumerate(daily.items, 1):
                if len(item.accessibility.strip()) < 4 or not re.search(
                        r"轮椅|无障碍|坡道|电梯|接送|代步|无障碍车", item.accessibility):
                    errors.append(f"{prefix}.item{index}.accessibility_missing")
        if daily.cost_max < daily.cost_min:
            errors.append(f"{prefix}.budget_range_invalid")
        total_min += daily.cost_min
        total_max += daily.cost_max
        if daily.cost_max == 0:
            warnings.append(f"{prefix}.budget_unknown")
            if "暂未核实" not in daily.cost_note and "待确认" not in daily.cost_note:
                errors.append(f"{prefix}.budget_unknown_precise_value")
        elif not re.search(r"参考|预估|AI推断|来源|已核实", daily.cost_note):
            errors.append(f"{prefix}.budget_source_missing")

        previous_end = None
        day_pois = set()
        for index, item in enumerate(daily.items, 1):
            path = f"{prefix}.item{index}"
            poi_key = _route_poi_key(item.name)
            if poi_key and not re.search(r"酒店|住宿|民宿|餐饮|自由活动|休息", item.category):
                if poi_key in day_pois:
                    errors.append(f"{prefix}.route_same_day_duplicate:{item.name}")
                elif poi_key in seen_pois:
                    first_day, first_name = seen_pois[poi_key]
                    errors.append(f"route_duplicate_poi:{first_name}@day{first_day}/day{day}")
                else:
                    seen_pois[poi_key] = (day, item.name)
                day_pois.add(poi_key)
            if senior:
                if not _has_senior_accessibility(item.accessibility):
                    errors.append(f"{path}.senior_accessibility_missing")
                if not _has_senior_backup(item.backup):
                    errors.append(f"{path}.senior_backup_missing")
                if re.search(r"暂未核实|待确认", item.accessibility):
                    warnings.append(f"{path}.senior_accessibility_unknown")
            start = _clock_minutes(item.planned_start)
            end = _clock_minutes(item.planned_end)
            if start is None or end is None:
                errors.append(f"{path}.planned_time_invalid")
            elif end <= start:
                errors.append(f"{path}.time_conflict")
            elif item.visit_duration_min > end - start:
                errors.append(f"{path}.duration_conflict")
            if previous_end is not None and start is not None:
                leg = daily.transport_legs[index - 2] if index - 2 < len(daily.transport_legs) else None
                travel = leg.duration_min if leg else None
                if travel is not None and previous_end + travel > start:
                    errors.append(f"{path}.transport_time_conflict")
            previous_end = end
            available = _fact_available(data, item.category)
            for fact_name in ("ticket", "opening", "reservation", "session"):
                _validate_fact(f"{path}.{fact_name}", getattr(item, fact_name), available, errors, warnings)

        expected_legs = max(0, len(daily.items) - 1)
        if len(daily.transport_legs) != expected_legs:
            errors.append(f"{prefix}.transport_leg_count:{len(daily.transport_legs)}/{expected_legs}")
        for index, leg in enumerate(daily.transport_legs, 1):
            path = f"{prefix}.leg{index}"
            if index <= expected_legs:
                if leg.origin != daily.items[index - 1].name or leg.destination != daily.items[index].name:
                    errors.append(f"{path}.route_mismatch")
            if leg.duration_status == "unknown":
                warnings.append(f"{path}.duration_unknown")
                if leg.duration_min is not None:
                    errors.append(f"{path}.unknown_precise_duration")
            elif leg.duration_min is None:
                errors.append(f"{path}.duration_missing")
            if leg.duration_status == "verified" and (
                    not leg.source.strip() or "AI推断" in leg.source):
                errors.append(f"{path}.unverified_precise_duration")
            if leg.duration_status == "estimated" and not leg.source.strip():
                errors.append(f"{path}.source_missing")

    # 每日费用说明只能引用当天活动；出现其它天的 POI 说明是跨日串用。
    day_names = {}
    for daily in plan.daily_plans:
        day_names[daily.day] = [item.name for item in daily.items
                                if _is_poi_item(item) or _is_dining_item(item)]
    for daily in plan.daily_plans:
        note = str(getattr(daily, "cost_note", "") or "")
        for other_day, names in day_names.items():
            if other_day == daily.day:
                continue
            for name in names:
                if len(name) >= 3 and name in note and name not in day_names.get(daily.day, []):
                    errors.append(f"day{daily.day}.cost_cross_day:{name}")

    map_route_mismatch = []
    name_keys = {_route_poi_key(item.name) for daily in plan.daily_plans for item in daily.items}
    for point in plan.map_route:
        if _route_poi_key(point) not in name_keys:
            map_route_mismatch.append(point)
    for point in map_route_mismatch:
        errors.append(f"map_route_mismatch:{point}")
    budget = _budget_context(data)
    limit = budget.get("limit")
    if total_min > total_max:
        errors.append(f"budget_range_invalid:{total_min:g}/{total_max:g}")
    if limit is not None and total_max > limit:
        errors.append(f"budget_exceeds:{total_max:g}/{limit:g}")
    elif limit is not None and total_max > limit * 0.9:
        warnings.append(f"budget_near_limit:{total_max:g}/{limit:g}")
    if budget.get("per_person") is not None and budget.get("limit") is None:
        warnings.append("budget_per_person_people_unknown")
    include_lodging = bool(data.get("budget_include_lodging"))
    budget["include_lodging"] = include_lodging
    effective_max = total_max
    lodging = _lodging_estimate(data)
    if lodging:
        grand_min = total_min + lodging["min"]
        grand_max = total_max + lodging["max"]
        budget.update({"lodging": lodging, "grand_total_min": grand_min,
                       "grand_total_max": grand_max})
        if include_lodging:
            effective_max = grand_max
            budget["effective_total_max"] = grand_max
            if limit is not None and total_max <= limit < grand_max:
                errors.append(f"budget_exceeds_lodging:{grand_max:g}/{limit:g}")
        elif limit is not None and total_max <= limit < grand_max:
            warnings.append(f"budget_lodging_over_limit:{grand_max:g}/{limit:g}")
    # 第 8 章三档预算与逐日费用做数值一致性检查。
    section_items = getattr(plan, "sections", []) or []
    if len(section_items) >= 8:
        budget_text = " ".join(str(x) for x in (getattr(section_items[7], "items", None) or []))
        total_matches = re.findall(
            r"(?:全程|总预算|总花费|合计|总计)[^0-9]{0,12}(\d+(?:\.\d+)?)\s*(万)?元?",
            budget_text)
        if total_matches:
            declared = max(float(x) * (10000 if unit else 1) for x, unit in total_matches)
            if limit is not None and declared > limit:
                errors.append(f"section8.budget_exceeds:{declared:g}/{limit:g}")
            elif total_max > 0 and abs(declared - total_max) / total_max > 0.35:
                warnings.append(f"section8.budget_mismatch:{declared:g}/{total_max:g}")
            grand_min = (budget.get("grand_total_min") or 0)
            if grand_min and "住宿" in budget_text and declared < grand_min * 0.9:
                warnings.append(
                    f"section8.budget_lodging_mismatch:{declared:g}/{grand_min:g}")
        per_matches = re.findall(r"人均[^0-9]{0,8}(\d+(?:\.\d+)?)\s*(万)?元", budget_text)
        if per_matches and budget.get("per_person"):
            declared_person = max(float(x) * (10000 if unit else 1) for x, unit in per_matches)
            if abs(declared_person - float(budget["per_person"])) > 1:
                warnings.append(
                    f"section8.per_person_mismatch:{declared_person:g}/{budget['per_person']:g}")
    # 输出质量：餐饮不能全是泛化占位名；事实表有的门票不能被无故留空。
    dining_seen = {}
    for daily in plan.daily_plans:
        for item in daily.items:
            if not _is_dining_item(item):
                continue
            name = re.sub(r"\s+", "", str(item.name or ""))
            if "周边漫步" in name:
                warnings.append(f"day{daily.day}.dining_generic")
            if name in dining_seen:
                warnings.append(f"day{daily.day}.dining_duplicate")
            else:
                dining_seen[name] = daily.day
    # 正文质量：模板化空话单独标记，避免逐日正确但十章全是套话。
    generic_phrases = ("午餐与周边漫步", "当日景点周边餐馆", "感受当地文化",
                       "值得一游", "根据个人喜好", "视情况而定")
    for index, section in enumerate(getattr(plan, "sections", []) or [], 1):
        text = " ".join(str(item) for item in (getattr(section, "items", None) or []))
        for phrase in generic_phrases:
            if phrase in text:
                warnings.append(f"section{index}.generic_phrase")
    ticket_facts = set((data.get("ticket_facts") or {}).keys())
    if ticket_facts:
        for daily in plan.daily_plans:
            for item in daily.items:
                if not _is_poi_item(item) or item.ticket.status != "unknown":
                    continue
                item_key = _route_poi_key(item.name)
                if item_key and any(_same_poi_key(item_key, _route_poi_key(name))
                                    for name in ticket_facts):
                    warnings.append(f"day{daily.day}.ticket_fact_unused")
    # 总览必须覆盖每一天，避免第十章与逐日安排各说各话。
    if len(getattr(plan, "sections", []) or []) >= 3:
        overview = " ".join(str(x) for x in (plan.sections[2].items or []))
        markers = set()
        for day_text, day_short in re.findall(r"(?:第\s*(\d+)\s*天|D\s*(\d+)\b)", overview):
            value = day_text or day_short
            if value:
                markers.add(int(value))
        # 只在总览已经开始使用“第N天”结构时检查覆盖，避免把泛化样例误判。
        if markers:
            for daily in plan.daily_plans:
                if daily.day not in markers:
                    warnings.append(f"section3.day{daily.day}_missing")
    chain = _time_chain_snapshot(plan)
    warnings.extend(chain.get("warnings") or [])
    # 规则目录里的新增确定性检查：开放时间交叉校验 + 天气措施缺口。
    extra = plan_rules.extra_constraint_report(plan, data)
    errors.extend(extra["errors"])
    warnings.extend(extra["warnings"])
    errors = list(dict.fromkeys(errors))
    warnings = list(dict.fromkeys(warnings))
    status = "failed" if errors else ("degraded" if warnings else "passed")
    return {
        "status": status, "errors": errors, "warnings": warnings,
        "unknown_count": sum(1 for item in warnings if item.endswith("unknown")),
        "total_cost_min": total_min, "total_cost_max": total_max,
        "budget_limit": limit,
        "time_chain": chain,
        "budget": {
            **budget,
            "total_min": total_min, "total_max": total_max,
            "effective_total_max": effective_max,
            "within": (limit is None or effective_max <= limit),
            "remaining": (round(limit - effective_max, 2) if limit is not None else None),
        },
        "repair_feedback": "；".join(errors[:20]),
    }


def validate_legacy_executability(text: str, data: Dict[str, Any] = None) -> Dict[str, Any]:
    """Legacy 自由文本的共用底线；只检查可确定证据，不让 Critic 替代硬校验。"""
    data = data or {}
    text = str(text or "")
    errors: List[str] = []
    warnings: List[str] = []
    daily_text = text
    start = re.search(r"\*{0,2}四[、.]", text)
    end = re.search(r"\*{0,2}五[、.]", text)
    if start and end and end.start() > start.start():
        daily_text = text[start.start():end.start()]
    matches = list(re.finditer(r"第\s*(\d+|[一二三四五六七八九十])\s*天", daily_text))
    numeral_days = {name: index + 1 for index, name in enumerate("一二三四五六七八九十")}
    blocks: Dict[int, str] = {}
    for index, match in enumerate(matches):
        raw_day = match.group(1)
        day = int(raw_day) if raw_day.isdigit() else numeral_days.get(raw_day, 0)
        stop = matches[index + 1].start() if index + 1 < len(matches) else len(daily_text)
        if day:
            blocks[day] = daily_text[match.start():stop]
    try:
        expected_days = max(1, min(int(data.get("days") or len(blocks) or 1), 10))
    except (TypeError, ValueError):
        expected_days = len(blocks) or 1
    special = plan_rules.effective_special_text(data)
    wheelchair = bool(re.search(r"轮椅|无障碍|行动不便|残障", special))
    senior = bool(re.search(r"老人|银发|高龄", special))
    child = bool(re.search(r"儿童|亲子", special))
    heat = "高温" in special
    heavy_rain = bool(re.search(r"暴雨|持续降雨|强降雨|降雨", special))
    field_split = r"\n|[；;]|，(?=(?:门票|票价|开放时间|营业时间|预约|场次|入园时段)\s*[：:])"
    route_occurrences: Dict[str, tuple] = {}
    senior_supports: Dict[str, int] = {}
    candidates = data.get("candidate_pois") or {}
    template_names = {str(name).strip() for name in (candidates.get("attractions") or []) if str(name).strip()}
    if candidates.get("hotel"):
        template_names.add(str(candidates["hotel"]).strip())
    for day in range(1, expected_days + 1):
        block = blocks.get(day)
        if not block:
            errors.append(f"days_mismatch:第{day}天")
            continue
        transport_lines = [line for line in block.splitlines() if "交通" in line]
        if not any(re.search(r"分钟|小时|暂未核实|待确认", line) for line in transport_lines):
            errors.append(f"day{day}.transport_missing")
        route_match = re.search(r"(?:当日(?:地图)?路线|逐日路线)\s*[：:]\s*([^\n]+)", block)
        if not route_match:
            errors.append(f"day{day}.daily_route_missing")
        else:
            day_route = set()
            for point in re.split(r"\s*(?:→|->)\s*", route_match.group(1)):
                name = point.strip(" \t；;。")
                poi_key = _route_poi_key(name)
                if not poi_key:
                    continue
                template_names.add(name)
                # 住宿可连续使用，不与景点跨天重复混为一谈。
                if re.search(r"酒店|宾馆|民宿|客栈|青旅|度假村|住宿", name):
                    continue
                if poi_key in day_route:
                    errors.append(f"day{day}.route_same_day_duplicate:{name}")
                elif poi_key in route_occurrences:
                    first_day, first_name = route_occurrences[poi_key]
                    errors.append(f"route_duplicate_poi:{first_name}@day{first_day}/day{day}")
                else:
                    route_occurrences[poi_key] = (day, name)
                day_route.add(poi_key)
        clauses = [part.strip() for part in re.split(field_split, block) if part.strip()]
        labels = [("ticket", r"门票|票价"), ("opening", r"开放时间|营业时间"),
                  ("reservation", r"预约")]
        if re.search(r"演出|游船|夜游|剧场|分时", block):
            labels.append(("session", r"场次|入园时段"))
        for label, pattern in labels:
            claims = [clause for clause in clauses if re.search(r"(?:" + pattern + r")\s*[：:]", clause)]
            if not claims:
                errors.append(f"day{day}.{label}_missing")
            elif any(not re.search(r"来源|AI推断|暂未核实|待确认", claim)
                     for claim in claims
                     if not re.search(r"无需|不适用|免费", claim)):
                errors.append(f"day{day}.{label}_source_missing")
            if any(re.search(r"暂未核实|待确认", claim) for claim in claims):
                warnings.append(f"day{day}.{label}_unknown")
        if wheelchair and (not re.search(r"无障碍|轮椅", block) or not re.search(
                r"坡道|电梯|接送|代步|无障碍车", block)):
            errors.append(f"day{day}.accessibility_missing")
        if senior:
            if not _has_senior_rest_plan(block):
                errors.append(f"day{day}.senior_rest_plan_missing")
            if not _has_senior_walking_plan(block):
                errors.append(f"day{day}.senior_walking_plan_missing")
            hotel_transport = _senior_hotel_rest_transport_status(block)
            if hotel_transport == "missing":
                errors.append(f"day{day}.senior_hotel_rest_transport_missing")
            elif hotel_transport == "unknown":
                errors.append(f"day{day}.senior_hotel_rest_transport_unverified")
            if not _has_senior_accessibility(block):
                errors.append(f"day{day}.senior_accessibility_missing")
            if not _has_senior_backup(block):
                errors.append(f"day{day}.senior_backup_missing")
            if not _has_meal_plan(block):
                errors.append(f"day{day}.meal_missing")
            planned_minutes = [int(value) for value in re.findall(r"计划游览\s*(\d+)\s*分钟", block)]
            errors.extend(_senior_intensity_errors(f"day{day}", len(planned_minutes), planned_minutes))
            support_text = "".join(line.strip() for line in block.splitlines() if "适老执行" in line)
            template_names.update(re.findall(r"(?:回|返回)([^\s，；。]{2,30}酒店)午休", support_text))
            support_key = _senior_support_key(support_text, template_names)
            if support_key in senior_supports:
                errors.append(f"day{day}.senior_support_template")
            elif support_key:
                senior_supports[support_key] = day
        if child and not re.search(r"儿童|亲子|防走失", block):
            errors.append(f"day{day}.child_support_missing")
        if heat and not re.search(r"遮阴|补水|室内备选|避开午间|避开.*高温", block):
            errors.append(f"day{day}.heat_support_missing")
        if heavy_rain and not re.search(r"雨具|防滑|室内备选|避开积水", block):
            errors.append(f"day{day}.rain_support_missing")

    for index, line in enumerate(text.splitlines(), 1):
        for clause in re.split(r"[；;]", line):
            # 来源可以写在同行的另一个分句里（渲染器把费用与来源放在同一行）；
            # 只看当前分句会把「费用：约30元；来源：AI推断」误判成无来源。
            if (re.search(r"(?:[¥￥]\s*\d+|\d+(?:\.\d+)?\s*元)", clause)
                    and not re.search(r"来源|AI推断|暂未核实|待确认", clause)
                    and not re.search(r"来源|AI推断|暂未核实|待确认", line)):
                errors.append(f"unsourced_price_line:{index}")
                break
    if re.search(r"暂未核实|待确认", text):
        warnings.append("content_unknown")
    limit = _budget_limit(data)
    if limit is not None:
        for line in text.splitlines():
            if re.search(r"总预算|全程|总计|合计|总花费", line):
                amounts = [float(value) for value in re.findall(r"(\d+(?:\.\d+)?)\s*元", line)]
                if amounts and max(amounts) > limit:
                    errors.append(f"budget_exceeds:{max(amounts):g}/{limit:g}")
                    break
    errors = list(dict.fromkeys(errors))
    warnings = list(dict.fromkeys(warnings))
    # 天气措施缺口只作可见警告（实时天气可能不代表目标日期），不阻断发布。
    for flag in list(data.get("weather_flags") or []) + list(data.get("weather_flags_soft") or []):
        if plan_rules.weather_measure_gap(flag, text):
            warnings.append(f"weather_{'rain' if flag == '降雨' else 'heat'}_unaddressed")
    warnings = list(dict.fromkeys(warnings))
    status = "failed" if errors else ("degraded" if warnings else "passed")
    return {
        "status": status, "errors": errors, "warnings": warnings,
        "unknown_count": sum(1 for item in warnings if item.endswith("unknown")),
        "budget_limit": limit, "repair_feedback": "；".join(errors[:20]),
    }


def validate_scene_plan_constraints(plan: ScenePlan, data: Dict[str, Any] = None) -> List[str]:
    """校验不依赖模型判断的硬约束；返回可回传给执行器的失败项。"""
    data = data or {}
    errors = list(validate_executability(plan, data)["errors"])
    text = render_scene_plan(plan)
    city = str(data.get("city") or data.get("destination") or "").strip()
    if city and city not in text:
        errors.append(f"city_mismatch:{city}")
    scenario = " ".join(str(data.get(key) or "") for key in ("special_needs", "scenario", "revision_request"))
    if "高温" in scenario and re.search(r"雨夹雪|小雪|大雪|降雪|寒潮", text):
        errors.append("scenario_weather_conflict:高温场景使用了冰雪天气")
    return errors


def _clean_markdown_item(text: str) -> str:
    text = str(text).replace("|", "；").strip()
    text = re.sub(r"^\s*(?:[-•]\s+|\d+[.、]\s*)", "", text)
    text = re.sub(r"^(?:\*\*)?[一二三四五六七八九十]+、", "", text)
    return text.strip()


def _render_fact(label: str, fact: FactValue) -> str:
    value = str(fact.value or "暂未核实").strip()
    if fact.status == "unknown":
        value = value if any(word in value for word in ("暂未核实", "待确认")) else "暂未核实"
    status = {"verified": "已核实", "estimated": "参考估算", "unknown": "未核实"}[fact.status]
    source = f"来源：{fact.source}" if fact.source.strip() and value not in ("不适用", "无需") else ""
    # 来源与状态放在同一个括号内：legacy 校验器按「；」切分字段，来源不能落到下一段。
    detail = "；".join(part for part in (source, status) if part)
    return f"{label}：{value}（{detail}）"


def _render_daily_plans(plans: List[DailyPlan]) -> List[str]:
    lines = []
    for day in sorted(plans, key=lambda item: item.day):
        cost_note = str(day.cost_note or "暂未核实")
        if day.cost_max and "来源" not in cost_note and "暂未核实" not in cost_note:
            cost_note = f"来源：{cost_note}"
        lines.append(
            f"第{day.day}天（{day.date}）· {day.theme}；"
            f"当日费用参考 {day.cost_min:g}-{day.cost_max:g} 元（{cost_note}）；"
            f"特殊需求执行：{day.special_support or '无额外要求'}"
        )
        for index, item in enumerate(day.items):
            lines.append(
                f"{item.planned_start}-{item.planned_end} {item.name}【{item.category}】，"
                f"计划游览 {item.visit_duration_min} 分钟（计划时间不代表已核实开放时间）"
            )
            lines.append("；".join((
                _render_fact("门票", item.ticket), _render_fact("开放时间", item.opening),
                _render_fact("预约", item.reservation), _render_fact("场次/入园时段", item.session),
            )))
            if item.accessibility or item.backup:
                lines.append(f"无障碍/体力适配：{item.accessibility or '暂未核实'}；替代安排：{item.backup or '暂未提供'}")
            if index < len(day.transport_legs):
                leg = day.transport_legs[index]
                duration = (f"{leg.duration_min} 分钟" if leg.duration_min is not None else "暂未核实")
                lines.append(
                    f"交通：{leg.origin} → {leg.destination}；{leg.mode}；{duration}"
                    f"（{leg.duration_status}）；费用：{leg.cost_hint}；来源：{leg.source or '未标注'}"
                )
        route_names = [item.name for item in day.items if not _is_dining_item(item)]
        lines.append("当日地图路线：" + " → ".join(route_names or [item.name for item in day.items]))
    return lines


def render_scene_plan(plan: ScenePlan) -> str:
    """把结构化结果渲染为前端已有的十一章节 Markdown 合约。"""
    if not isinstance(plan, ScenePlan):
        plan = ScenePlan.model_validate(plan)
    blocks = []
    for index, (numeral, title, section) in enumerate(zip(SECTION_NUMERALS, SECTION_TITLES, plan.sections)):
        raw_items = _render_daily_plans(plan.daily_plans) if index == 3 else section.items
        lines = []
        for raw_item in raw_items:
            for raw_line in raw_item.splitlines():
                line = _clean_markdown_item(raw_line)
                if not line or re.fullmatch(r"[-=*_~|\s]{3,}", line):
                    continue
                lines.append(line if line.startswith("• ") else f"• {line}")
        if not lines:
            raise DeepPlanError(f"章节「{title}」没有有效内容")
        blocks.append(f"**{numeral}、{title}**\n" + "\n".join(lines))
    blocks.append("**十一、最终地图路线**\n地图路线：" + " → ".join(plan.map_route))
    return "\n\n".join(blocks)


_CRITIC_SUFFIX = """
[ROLE:critic]
你是独立审校 Agent。检查草稿是否完整覆盖十一章、符合用户约束、优先使用真实数据、
价格和时间有来源或对冲、没有编造，并且地图路线只含可搜索地名。
不要生成新行程，只输出结构化审校结果：
{"pass": true 或 false, "failed_checks": ["规则 id 或失败项代码"], "feedback": "具体修改意见"}。
"""

# 结构化输出字段语义（prompt 里的「规则为什么这样写」交给 plan_rules，这里只解释 Schema）。
_SCHEMA_REMINDER = (
    "daily_plans 必须覆盖每一天，sections 第4章只写摘要，详细日程由 daily_plans 自动渲染。"
    "每两个相邻活动必须各有一条 transport_legs，origin/destination 与活动 name 完全一致；"
    "planned_start/end 是计划时间，opening 才是开放时间。ticket/opening/reservation/session 均使用"
    " verified/estimated/unknown 三态；无来源精确结论禁止标 verified，未知时 value 只能写暂未核实。"
    "不适用的字段 value 写不适用。每日费用必须给区间及来源说明；map_route 只能从活动 name 中原样选取。"
)


class CritiqueResult(BaseModel):
    """审校 Agent 的结构化输出；pass 通过别名避开 Python 关键字。"""

    model_config = ConfigDict(populate_by_name=True)

    passed: bool = Field(..., alias="pass")
    failed_checks: List[str] = Field(default_factory=list)
    feedback: str = ""
    repair_days: List[int] = Field(default_factory=list, max_length=10)
    repair_sections: List[int] = Field(default_factory=list, max_length=10)


def _planner_user_content(constraints: Dict[str, Any]) -> str:
    keys = ("city", "destination", "days", "budget", "relationship", "travelers",
            "special_needs", "scenario", "pace", "transport_mode", "revision_request")
    payload = {key: (constraints or {}).get(key) for key in keys
               if (constraints or {}).get(key) not in (None, "")}
    return ("用户需求：\n" + json.dumps(payload, ensure_ascii=False, indent=2)
            + "\n\n请产出可核对的检查清单 JSON。")


def _checklist_text(checklist: Dict[str, Any]) -> str:
    lines = []
    for item in (checklist or {}).get("items") or []:
        keywords = "、".join(item.get("keywords") or [])
        lines.append(f"- [{item.get('rule_id')}] {item.get('requirement') or ''}"
                     + (f"（关键词：{keywords}）" if keywords else ""))
    return "\n".join(lines) or "- 无额外清单，按规则目录执行"


def _validate_plan(plan: ScenePlan, constraints: Dict[str, Any]) -> Dict[str, Any]:
    """合并可执行性校验与场景硬约束（城市/天气冲突等），供规划图 validate 节点使用。"""
    report = validate_executability(plan, constraints)
    errors = list(dict.fromkeys(
        list(report.get("errors") or []) + validate_scene_plan_constraints(plan, constraints)))
    report["errors"] = errors
    report["status"] = "failed" if errors else report.get("status", "degraded")
    if errors:
        logger.warning("深链路硬校验失败：%s", errors[:8])
    return report


# ==================== 分段结构化生成 ====================
# 一次 tool_call 输出 7 天逐日计划 + 10 章正文，很容易触到 8192 输出上限或被截断，
# 表现为「结构化输出为空」。这里拆成：
#   planner → 逐日计划（每批最多 4 天）→ 十章正文 → 合并 → 校验 → 审校。
# 逐日计划是硬结构，失败直接报错；正文失败回退到确定性正文，不改变逐日结构。

_DAILY_REMINDER = (
    "只输出 daily_plans，不输出 sections 或 map_route；day 必须是实际天数（本批范围内）；"
    "每天 1-2 个活动；相邻活动必须各有一条 transport_legs，origin/destination 与活动 name 完全一致；"
    "planned_start/end 是计划时间，opening 才是开放时间；ticket/opening/reservation/session 用"
    " verified/estimated/unknown 三态，无来源精确结论禁止标 verified，未知时 value 只能写暂未核实；"
    "每日费用给区间及来源说明；同一 POI 在本批次及后续批次都不得重复；"
    "餐饮节点必须写具体当地菜品名称（用候选美食），不得写「午餐与周边漫步」一类泛化名称；"
    "有门票/开放事实表时逐项采用并注明来源，无数据才写暂未核实；"
    "预算必须按人均/总价口径写清，逐日费用合计不得超过用户预算上限；"
    "不得使用「唯一」「最顶级」「第一选择」等绝对化表述。"
)

_SECTIONS_REMINDER = (
    "只输出 sections，必须 10 章，顺序固定：画像、数据来源、总览、每日安排摘要、偏好平衡、"
    "消费转化、文创推荐、三档预算、异常替代、方案优势；第4章只写摘要（详细日程由系统渲染）；"
    "每章 1-3 条要点；价格/时间没有来源就写「暂未核实」；餐饮写具体当地菜名；"
    "预算写清人均/总价口径，三档预算与逐日费用合计保持一致；不要输出 map_route；"
    "禁止使用「唯一」「最顶级」「第一选择」等绝对化表述。"
)


def _candidate_summary(constraints: Dict[str, Any]) -> str:
    candidates = (constraints.get("candidate_pois") or {}).get("attractions") or []
    details = constraints.get("candidate_details") or {}
    facts = constraints.get("ticket_facts") or {}
    lines = []
    def _fact_for(name: str) -> Dict[str, Any]:
        if name in facts:
            return facts.get(name) or {}
        parts = [name] + [p.strip() for p in re.split(r"[+＋/、]", name) if p.strip()]
        best, best_score = {}, 0
        for key, value in facts.items():
            if not key or not isinstance(value, dict):
                continue
            for part in parts:
                if part and (part in key or key in part):
                    score = len(part) if part in key else 0
                    if score > best_score:
                        best, best_score = value, score
        return best

    for name in candidates[:10]:
        local = str((details.get(name) or {}).get("ticket") or "").strip()
        fact = _fact_for(name)
        parts = []
        if fact.get("ticket"):
            parts.append(f"门票 {fact['ticket']}（来源：{fact.get('source') or '实时数据'}）")
        if fact.get("opening"):
            parts.append(f"开放 {fact['opening']}")
        if not parts and local:
            parts.append(f"本地参考票价：{local}")
        lines.append(f"- {name}" + ("：" + "；".join(parts) if parts else "（票价待核实）"))
    hotels = constraints.get("hotel_options") or []
    if hotels:
        lines.append("\n## 飞猪酒店候选（展示价，以下单页为准）")
        for hotel in hotels[:5]:
            lines.append(f"- {hotel.get('name')}｜{hotel.get('star') or '酒店'}｜"
                         f"¥{hotel.get('price') or '?'} 起/晚｜{hotel.get('address') or ''}")
    meals = constraints.get("food_meals") or []
    if meals:
        names = [str(m.get("name") if isinstance(m, dict) else m) for m in meals if m]
        lines.append("\n## 当地美食（餐饮节点必须使用其中的具体菜名）")
        lines.append("、".join(names[:8]))
    return "\n".join(lines) or "- 无候选，按城市常识推荐，但不得编造精确价格/时间"


def _daily_overview(plans: List[DailyPlan]) -> str:
    lines = []
    for daily in sorted(plans, key=lambda item: item.day):
        names = " → ".join(item.name for item in daily.items if not _is_dining_item(item))
        lines.append(f"第{daily.day}天（{daily.theme or '核心体验'}）：{names}")
    return "\n".join(lines)


def _batch_ranges(days: int) -> List[tuple]:
    if days <= 4:
        return [(1, days)]
    return [(1, 4), (5, days)]


def _align_batch(plans: List[DailyPlan], start: int, end: int):
    """把模型返回的批次按请求天数对齐；多出来的丢弃，缺的交给确定性补位。"""
    ordered = sorted(plans, key=lambda item: item.day)
    aligned: List[DailyPlan] = []
    missing: List[int] = []
    for offset, day in enumerate(range(start, end + 1)):
        if offset < len(ordered):
            plan = ordered[offset]
            plan.day = day
            aligned.append(plan)
        else:
            missing.append(day)
    return aligned, missing


def _deterministic_day(day: int, used_names: set, constraints: Dict[str, Any]) -> DailyPlan:
    """逐日批次缺一天时补一个诚实、可校验的活动；不编造精确事实。"""
    candidates = (constraints.get("candidate_pois") or {}).get("attractions") or []
    details = constraints.get("candidate_details") or {}
    name = next((item for item in candidates if item not in used_names), "")
    if name:
        ticket = str((details.get(name) or {}).get("ticket") or "").strip()
        item = ExecutionItem(
            name=name, category="景点", planned_start="09:00", planned_end="11:00",
            visit_duration_min=120,
            ticket=FactValue(
                value=ticket or "暂未核实",
                status="estimated" if ticket else "unknown",
                source="本地知识库（参考）" if ticket else "",
            ),
            opening=FactValue(value="暂未核实", status="unknown", source=""),
            reservation=FactValue(value="暂未核实", status="unknown", source=""),
            session=FactValue(value="不适用", status="verified", source="行程安排"),
            accessibility="按现场设施确认",
            backup="体力不足时减少步行，就近休息",
        )
        category = "景点"
    else:
        item = ExecutionItem(
            name=f"城市漫步·自由活动{'ABCDEFGHIJ'[(day - 1) % 10]}",
            category="自由活动", planned_start="09:00", planned_end="11:00",
            visit_duration_min=120,
            ticket=FactValue(value="不适用", status="verified", source="行程安排"),
            opening=FactValue(value="不适用", status="verified", source="行程安排"),
            reservation=FactValue(value="不适用", status="verified", source="行程安排"),
            session=FactValue(value="不适用", status="verified", source="行程安排"),
            accessibility="按现场设施确认",
            backup="体力不足时减少步行，就近休息",
        )
        category = "自由活动"
    return DailyPlan(
        day=day, date="待确认", theme="核心体验", items=[item],
        transport_legs=[], special_support="按体力安排，午休就近；具体执行以现场为准",
        cost_min=100, cost_max=300, cost_note="AI推断参考区间",
    )


def _generate_daily_batch(
    call_llm_fn: Callable[..., Dict[str, Any]],
    user_input: str,
    start: int,
    end: int,
    constraints: Dict[str, Any],
    checklist: Dict[str, Any],
    feedback: str,
    model: Optional[str],
    used_names: Optional[set] = None,
) -> Dict[str, Any]:
    used_names = used_names or set()
    prompt = (
        "[ROLE:executor-daily]\n"
        f"你是逐日计划生成器。只生成第 {start}-{end} 天的 daily_plans，不生成正文。\n"
        + _DAILY_REMINDER
        + "\n\n## 候选景点（优先使用，不得跨天重复）\n"
        + _candidate_summary(constraints)
        + ("\n\n## 前几批已使用（本批严禁再用）\n- " + "、".join(sorted(used_names))
           if used_names else "")
        + "\n\n## 硬约束\n"
        + plan_rules.constraints_prompt("deep")
        + "\n\n## 检查清单\n"
        + _checklist_text(checklist)
    )
    if feedback:
        prompt += "\n\n## 上一版问题（必须逐条修正）\n" + feedback
    content = (
        user_input
        + f"\n\n【本批范围】第{start}-{end}天。day 字段必须是 {start}-{end} 中的实际天数。"
        + f"\n\n【目的地参数】\n{_planner_user_content(constraints)}"
    )
    return generate_structured(
        DailyPlanBatch,
        call_llm_fn,
        content,
        mode="tool",
        skill_name="plan",
        extra_instruction=prompt,
        max_repair=1,
        tool_name="submit_daily_plans",
        llm_model=model,
    )


def _generate_daily_plans(
    call_llm_fn: Callable[..., Dict[str, Any]],
    user_input: str,
    constraints: Dict[str, Any],
    checklist: Dict[str, Any],
    feedback: str,
    model: Optional[str],
) -> tuple:
    try:
        days = max(1, min(int(constraints.get("days") or 3), 10))
    except (TypeError, ValueError):
        days = 3
    ranges = _batch_ranges(days)
    try:
        concurrency = max(1, min(int(os.getenv("SMARTTOURISM_PLAN_BATCH_CONCURRENCY", "1") or 1), 3))
    except (TypeError, ValueError):
        concurrency = 2

    candidates = (constraints.get("candidate_pois") or {}).get("attractions") or []
    batch_constraints = []
    if len(ranges) <= 1 or not candidates:
        batch_constraints = [constraints for _ in ranges]
    else:
        # 并行批次不能共享 used_names，先按天数比例切分候选，避免两批都抢同一批景点。
        offset = 0
        for index, (start_day, end_day) in enumerate(ranges):
            span = end_day - start_day + 1
            if index == len(ranges) - 1:
                take = len(candidates) - offset
            else:
                take = max(1, int(round(len(candidates) * span / max(1, days))))
                take = min(take, max(0, len(candidates) - offset - 1))
            subset = candidates[offset:offset + take]
            offset += take
            one = dict(constraints)
            pois = dict(constraints.get("candidate_pois") or {})
            pois["attractions"] = subset
            one["candidate_pois"] = pois
            batch_constraints.append(one)

    def _run_batch(start_day: int, end_day: int, batch_data: Dict[str, Any]) -> Dict[str, Any]:
        return _generate_daily_batch(
            call_llm_fn, user_input, start_day, end_day, batch_data, checklist,
            feedback, model, used_names=set())

    results = {}
    if concurrency > 1 and len(ranges) > 1:
        with ThreadPoolExecutor(max_workers=min(concurrency, len(ranges)),
                                thread_name_prefix="plan-batch") as pool:
            futures = {
                pool.submit(_run_batch, start_day, end_day, batch_constraints[index]):
                (start_day, end_day)
                for index, (start_day, end_day) in enumerate(ranges)
            }
            for future, (start_day, end_day) in futures.items():
                try:
                    results[(start_day, end_day)] = future.result()
                except Exception as exc:  # noqa: BLE001
                    results[(start_day, end_day)] = {"data": None, "errors": [str(exc)[:200]]}
    else:
        for index, (start_day, end_day) in enumerate(ranges):
            results[(start_day, end_day)] = _run_batch(start_day, end_day, batch_constraints[index])

    plans: List[DailyPlan] = []
    used_names: set = set()
    meta = {"batches": len(ranges), "filled_days": [], "routes": [],
            "batch_concurrency": concurrency if len(ranges) > 1 else 1}
    for start_day, end_day in ranges:
        result = results.get((start_day, end_day)) or {"data": None, "errors": ["批次未返回"]}
        data = result.get("data")
        if data is None:
            raise DeepPlanError(
                f"逐日计划第{start_day}-{end_day}天结构化生成失败：" + "；".join(result.get("errors") or ["空输出"]),
                code="executor_structured_output",
                details={"failure_reason": "executor_structured_output",
                         "errors": result.get("errors") or [], "batch": [start_day, end_day]},
            )
        aligned, missing = _align_batch(data.daily_plans, start_day, end_day)
        for plan in aligned:
            plans.append(plan)
            used_names.update(item.name for item in plan.items)
        for day in missing:
            plans.append(_deterministic_day(day, used_names, constraints))
            meta["filled_days"].append(day)
        meta["routes"].append([start_day, end_day])

    plans.sort(key=lambda item: item.day)
    if len(plans) != days:
        raise DeepPlanError(
            f"逐日计划天数不完整：期望 {days} 天，实际 {len(plans)} 天",
            code="executor_structured_output",
            details={"failure_reason": "executor_structured_output", "days": days, "got": len(plans)},
        )
    plans = _dedupe_plans(plans, constraints)
    plans = _rebalance_free_days(plans, constraints)
    _apply_skeleton_themes(plans, constraints)
    _apply_output_quality_fixes(plans, constraints)
    return plans, meta


def _deterministic_sections(plans: List[DailyPlan], constraints: Dict[str, Any]) -> List[PlanSection]:
    """正文生成失败时的确定性十章：结构完整、事实诚实，不退化成两章兜底。"""
    city = str(constraints.get("city") or constraints.get("destination") or "目的地")
    days = len(plans)
    relationship = str(constraints.get("relationship") or "未明确")
    travelers = str(constraints.get("travelers") or "未明确")
    special = plan_rules.effective_special_text(constraints) or "无"
    overview = _daily_overview(plans)
    candidates = (constraints.get("candidate_pois") or {}).get("attractions") or []
    budget = str(constraints.get("budget") or "中等")
    return [
        PlanSection(items=[f"目的地{city}，{days}天，同行关系：{relationship}，人数：{travelers}。",
                          f"特殊需求：{special}；按慢节奏与少折返原则安排。"]),
        PlanSection(items=["门票/开放时间优先使用本地知识库，其余标注「暂未核实」。",
                          "天气仅作参考，未确认出行日期时不冒充目标日期实况。"]),
        PlanSection(items=[f"{days}天覆盖 {len(candidates)} 个候选景点，按地理邻近度分天。", overview]),
        PlanSection(items=["每日详细时间、交通段与费用见下方逐日执行表。"]),
        PlanSection(items=["多人同行时按各自偏好分配停留时间，冲突点给替代选项。"]),
        PlanSection(items=["消费点以门票、餐饮、文创为主，按需选择，不强行推销。"]),
        PlanSection(items=["文创/伴手礼优先本地非遗与博物馆商店，具体门店以现场为准。"]),
        PlanSection(items=[f"预算档位：{budget}；住宿/餐饮/交通为参考区间，以实际支付为准。"]),
        PlanSection(items=["雨天改为室内博物馆/茶馆；体力不足时减少下午活动。"]),
        PlanSection(items=["方案按候选景点容量与人流时段分配，避免重复折返。"]),
    ]


def _generate_sections(
    call_llm_fn: Callable[..., Dict[str, Any]],
    user_input: str,
    base_system: str,
    constraints: Dict[str, Any],
    checklist: Dict[str, Any],
    plans: List[DailyPlan],
    feedback: str,
    model: Optional[str],
) -> tuple:
    prompt = (
        "[ROLE:sections]\n"
        "你是行程正文写作者。逐日计划已生成，你只写十章正文，不重新安排景点。\n"
        + _SECTIONS_REMINDER
        + "\n\n## 已生成的逐日安排\n"
        + _daily_overview(plans)
        + "\n\n## 候选与数据来源\n"
        + _candidate_summary(constraints)
        + "\n\n## 硬约束\n"
        + plan_rules.constraints_prompt("deep")
        + "\n\n## 检查清单\n"
        + _checklist_text(checklist)
        + "\n\n## 原规划要求\n"
        + base_system
    )
    if feedback:
        prompt += "\n\n## 上一版问题（必须逐条修正）\n" + feedback
    content = (
        user_input
        + "\n\n【已生成逐日安排】\n" + _daily_overview(plans)
        + "\n\n请只输出十章正文 JSON。"
    )
    result = generate_structured(
        PlanSections,
        call_llm_fn,
        content,
        mode="tool",
        skill_name="plan",
        extra_instruction=prompt,
        max_repair=1,
        tool_name="submit_plan_sections",
        llm_model=model,
    )
    data = result.get("data")
    if data is None:
        return _deterministic_sections(plans, constraints), {
            "mode": "deterministic", "errors": result.get("errors") or [],
        }
    sections = data.sections
    # 第三章（索引 2）必须和逐日计划一致；模型常凭记忆写 D3/D7，直接覆盖成事实摘要。
    if len(sections) >= 4:
        sections[2] = PlanSection(items=[
            f"共{len(plans)}天，按区域聚类减少折返；逐日安排如下：",
            _daily_overview(plans),
        ])
        sections[3] = PlanSection(items=["每日详细时间、交通段与费用见下方逐日执行表。"])
    _sanitize_sections(sections)
    return sections, {"mode": "llm"}


def _free_item_for_day(day: int) -> ExecutionItem:
    return ExecutionItem(
        name=f"城市漫步·自由活动{'ABCDEFGHIJ'[(day - 1) % 10]}",
        category="自由活动", planned_start="09:00", planned_end="11:00",
        visit_duration_min=120,
        ticket=FactValue(value="不适用", status="verified", source="行程安排"),
        opening=FactValue(value="不适用", status="verified", source="行程安排"),
        reservation=FactValue(value="不适用", status="verified", source="行程安排"),
        session=FactValue(value="不适用", status="verified", source="行程安排"),
        accessibility="优先选择有坡道、电梯与无障碍卫生间的场所，具体以现场为准",
        backup="体力不足时减少步行，就近休息",
    )


def _replace_with_candidate(item: ExecutionItem, name: str,
                            constraints: Dict[str, Any]) -> ExecutionItem:
    ticket = str(((constraints.get("candidate_details") or {}).get(name) or {}).get("ticket") or "").strip()
    return ExecutionItem(
        name=name,
        category="景点",
        planned_start=item.planned_start,
        planned_end=item.planned_end,
        visit_duration_min=item.visit_duration_min,
        ticket=FactValue(
            value=ticket or "暂未核实",
            status="estimated" if ticket else "unknown",
            source="本地知识库（参考）" if ticket else "",
        ),
        opening=FactValue(value="暂未核实", status="unknown", source=""),
        reservation=FactValue(value="暂未核实", status="unknown", source=""),
        session=FactValue(value="不适用", status="verified", source="行程安排"),
        accessibility=item.accessibility or "按现场设施确认",
        backup=item.backup or "体力不足时减少步行，就近休息",
    )


def _sync_day_legs(daily: DailyPlan) -> None:
    old = {(leg.origin, leg.destination): leg for leg in (daily.transport_legs or [])}
    legs = []
    for first, second in zip(daily.items, daily.items[1:]):
        legs.append(old.get((first.name, second.name)) or TransportLeg(
            origin=first.name, destination=second.name, mode="待确认",
            duration_min=None, duration_status="unknown",
            cost_hint="暂未核实", source="待核实",
        ))
    daily.transport_legs = legs


_TIME_SLOTS = {
    1: [("09:00", "11:00")],
    2: [("09:00", "11:30"), ("13:30", "16:00")],
    3: [("09:00", "11:00"), ("12:30", "14:00"), ("15:00", "17:00")],
    4: [("09:00", "10:30"), ("11:30", "13:00"), ("14:00", "15:30"), ("16:30", "18:00")],
    5: [("08:30", "10:00"), ("10:45", "12:15"), ("13:30", "15:00"),
        ("15:45", "17:15"), ("18:00", "19:30")],
}


def _is_dining_item(item: ExecutionItem) -> bool:
    return "餐饮" in str(item.category or "") or "午餐" in str(item.name or "")


def _dining_item(day: int, constraints: Dict[str, Any] = None) -> ExecutionItem:
    constraints = constraints or {}
    meals = constraints.get("food_meals") or []
    dish = ""
    if meals:
        index = (max(1, int(day)) - 1) % len(meals)
        item = meals[index]
        base = str(item.get("name") if isinstance(item, dict) else item or "").strip()
        must_try = item.get("must_try") if isinstance(item, dict) else None
        if base and isinstance(must_try, list) and must_try:
            round_no = (max(1, int(day)) - 1) // max(1, len(meals))
            signature = str(must_try[round_no % len(must_try)] or "").strip()
            dish = f"{base}·{signature}" if signature else base
        else:
            dish = base
    if dish:
        cycle = (max(1, int(day)) - 1) // max(1, len(meals))
        suffix = "（二刷）" if cycle and not (isinstance(must_try, list) and must_try) else ""
        name = f"午餐：{dish}{suffix}"
        accessibility = f"品尝当地特色「{dish}」；优先选择有座位、少台阶的餐馆，具体餐厅以现场为准"
        backup = f"若「{dish}」排队过长，改选同商圈同类餐馆"
    else:
        name = f"午餐与周边漫步{'ABCDEFGHIJ'[(day - 1) % 10]}"
        accessibility = "就餐与步行以现场为准，优先选择有座位、少台阶的餐馆"
        backup = "体力不足时取消漫步，回座休息"
    return ExecutionItem(
        name=name,
        category="餐饮", planned_start="12:30", planned_end="14:00",
        visit_duration_min=90,
        ticket=FactValue(value="不适用", status="verified", source="行程安排"),
        opening=FactValue(value="不适用", status="verified", source="行程安排"),
        reservation=FactValue(value="不适用", status="verified", source="行程安排"),
        session=FactValue(value="不适用", status="verified", source="行程安排"),
        accessibility=accessibility,
        backup=backup,
    )


def _is_poi_item(item: ExecutionItem) -> bool:
    return not _is_free_activity(item) and not _is_dining_item(item)


def _insert_dining_item(items: List[ExecutionItem], day: int,
                        constraints: Dict[str, Any] = None) -> List[ExecutionItem]:
    if not items or all(_is_free_activity(item) for item in items) \
            or any(_is_dining_item(item) for item in items):
        return items
    dining = _dining_item(day, constraints)
    if len(items) == 1:
        return items + [dining]
    # 两个景点时把午餐放在中间，避免被时间槽排到傍晚。
    return [items[0], dining] + items[1:]


def _normalize_day_times(daily: DailyPlan) -> None:
    """按固定时间槽重排活动，并尊重已核实的交通耗时，避免时间冲突。"""
    slots = _TIME_SLOTS.get(min(max(len(daily.items), 1), 5), _TIME_SLOTS[5])

    def _fmt(minutes: int) -> str:
        minutes = max(0, min(int(minutes), 23 * 60 + 59))
        return f"{minutes // 60:02d}:{minutes % 60:02d}"

    previous_end = None
    for index, (item, (start, end)) in enumerate(zip(daily.items, slots)):
        start_min = _clock_minutes(start) or 0
        end_min = _clock_minutes(end) or start_min + 60
        duration = max(15, min(end_min - start_min, 720))
        if _is_dining_item(item):
            duration = min(duration, 90)
        if index > 0 and previous_end is not None:
            leg = daily.transport_legs[index - 1] if index - 1 < len(daily.transport_legs) else None
            travel = leg.duration_min if leg else None
            if travel is not None and previous_end + travel > start_min:
                start_min = previous_end + travel
        item.planned_start = _fmt(start_min)
        item.planned_end = _fmt(start_min + duration)
        item.visit_duration_min = duration
        previous_end = start_min + duration


def _rebalance_free_days(plans: List[DailyPlan], constraints: Dict[str, Any]) -> List[DailyPlan]:
    """候选够用却出现自由活动日时，把前面 2 个活动的天匀一个过来。

    模型常把 9 个景点塞进前 5 天，第 6/7 天只能写自由活动；这里确定性重分配，
    保证候选充足时每天的行程都有真实景点。
    """
    changed = True
    while changed:
        changed = False
        targets = [daily for daily in plans
                   if not any(_is_poi_item(item) for item in daily.items)]
        donors = sorted(
            [daily for daily in plans
             if sum(1 for item in daily.items if _is_poi_item(item)) > 1],
            key=lambda daily: -sum(1 for item in daily.items if _is_poi_item(item)),
        )
        if not targets or not donors:
            break
        for target in targets:
            if not donors:
                break
            donor = donors[0]
            movable = [item for item in donor.items if _is_poi_item(item)]
            if len(movable) <= 1:
                donors.pop(0)
                continue
            item = movable[-1]
            donor.items.remove(item)
            target.items = _insert_dining_item([item], target.day, constraints)
            _sync_day_legs(donor)
            _sync_day_legs(target)
            _normalize_day_times(donor)
            _normalize_day_times(target)
            changed = True
            donors = sorted(
                [daily for daily in plans
                 if sum(1 for item in daily.items if _is_poi_item(item)) > 1],
                key=lambda daily: -sum(1 for item in daily.items if _is_poi_item(item)),
            )
    return plans


def _sanitize_absolute_text(text: str) -> str:
    text = str(text or "")
    return (text.replace("唯一", "主要").replace("最顶级", "优先")
            .replace("第一选择", "优先").replace("绝对", "通常"))


def _sanitize_sections(sections: List[PlanSection]) -> None:
    for section in sections or []:
        section.items = [_sanitize_absolute_text(item) for item in (section.items or [])]


def _fix_last_day_theme(plans: List[DailyPlan], constraints: Dict[str, Any]) -> None:
    try:
        days = max(1, min(int(constraints.get("days") or len(plans) or 1), 10))
    except (TypeError, ValueError):
        days = len(plans) or 1
    for daily in plans:
        if daily.day == days and re.search(r"抵达|初探", str(daily.theme or "")):
            daily.theme = "返程与收尾"


def _enforce_night_show(plans: List[DailyPlan], constraints: Dict[str, Any]) -> None:
    special = " ".join(str(constraints.get(k) or "") for k in
                       ("special_needs", "scenario", "pace"))
    special += " " + " ".join(str(x) for x in (constraints.get("tags") or []))
    if not re.search(r"夜游|夜场|演出|千古情|夜", special):
        return

    def _fmt(minutes: int) -> str:
        return f"{minutes // 60:02d}:{minutes % 60:02d}"

    for daily in plans:
        show_index = next((i for i, item in enumerate(daily.items)
                           if "宋城" in item.name or "千古情" in item.name), -1)
        if show_index < 0:
            continue
        show = daily.items.pop(show_index)
        daily.items.append(show)
        _sync_day_legs(daily)
        _normalize_day_times(daily)
        start = 18 * 60
        if len(daily.items) > 1:
            previous_end = _clock_minutes(daily.items[-2].planned_end)
            leg = daily.transport_legs[-1] if daily.transport_legs else None
            travel = (leg.duration_min if leg else 0) or 0
            if previous_end is not None:
                start = max(start, previous_end + travel)
        show.planned_start = _fmt(start)
        show.planned_end = _fmt(min(start + 210, 23 * 60 + 30))
        show.visit_duration_min = 210


def _apply_output_quality_fixes(plans: List[DailyPlan], constraints: Dict[str, Any]) -> None:
    _fix_last_day_theme(plans, constraints)
    _enforce_night_show(plans, constraints)


def _apply_skeleton_themes(plans: List[DailyPlan], constraints: Dict[str, Any]) -> None:
    """逐日主题对齐骨架，避免正文总览与逐日安排各说各话。"""
    schedule = ((constraints.get("plan_skeleton") or {}).get("schedule") or [])
    for daily in plans:
        index = max(0, int(daily.day) - 1)
        if index < len(schedule):
            theme = str(schedule[index].get("theme") or "").strip()
            theme = re.sub(r"^第\s*\d+\s*天\s*[·:：-]\s*", "", theme)
            if theme:
                daily.theme = theme


def _same_poi_key(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    return len(shorter) >= 4 and shorter in longer


_SENIOR_REST_SPOTS = (
    "游客中心休息区", "酒店周边茶室", "附近商场休息区", "景区长椅",
    "博物馆休息区", "咖啡店靠窗座位", "游客驿站", "公园凉亭",
)


def _enforce_senior_execution(plans: List[DailyPlan], constraints: Dict[str, Any]) -> None:
    """对银发行程做确定性补位：强度、午休、午餐、步行与可撤安排必须逐日成立。"""
    special = plan_rules.effective_special_text(constraints)
    if not re.search(r"老人|银发|高龄", special):
        return
    for daily in sorted(plans, key=lambda item: item.day):
        poi_items = [item for item in daily.items if _is_poi_item(item)]
        if len(poi_items) > 2:
            drop = {id(item) for item in poi_items[2:]}
            daily.items = [item for item in daily.items if id(item) not in drop]
        _normalize_day_times(daily)
        for item in daily.items:
            if _is_poi_item(item):
                item.visit_duration_min = min(item.visit_duration_min, 150)
            if not _has_senior_backup(item.backup):
                item.backup = "体力不足时取消该点，改为就近休息"
            if not _has_senior_accessibility(item.accessibility):
                item.accessibility = "入口台阶/坡道、电梯与休息区以现场标识为准"
        support = str(daily.special_support or "").strip()
        if _senior_hotel_rest_transport_status(support) == "unknown":
            support = re.sub(
                r"(?:回|返回)[^，。；\n]{0,30}酒店[^，。；\n]{0,20}午休[^。；\n]*[。；]?",
                "", support)
        parts: List[str] = []
        spot = _SENIOR_REST_SPOTS[(max(1, int(daily.day)) - 1) % len(_SENIOR_REST_SPOTS)]
        if not _has_senior_rest_plan(support):
            parts.append(f"12:30-14:00 在{spot}午休，避开正午连续步行")
        if not _has_senior_walking_plan(support):
            parts.append("连续步行每段不超过15分钟，优先打车或景区接驳")
        if not _has_senior_backup(support):
            parts.append("体力不足时取消下午步行，改为茶室休息")
        if not _has_meal_plan(support):
            parts.append("午餐就近选择清淡餐馆，少油少盐")
        if _senior_hotel_rest_transport_status(support) == "unknown":
            parts.append("酒店往返交通未核实，午后就近休息，不默认回酒店")
        daily.special_support = "；".join(part for part in [support] + parts if part)
        _normalize_day_times(daily)
        _sync_day_legs(daily)


def _dedupe_plans(plans: List[DailyPlan], constraints: Dict[str, Any]) -> List[DailyPlan]:
    """跨批次选点可能撞车；按归一化 POI key 去重，避免括号/后缀变体绕过检查。"""
    candidates = (constraints.get("candidate_pois") or {}).get("attractions") or []
    seen = set()
    poi_seen = set()
    for daily in sorted(plans, key=lambda item: item.day):
        kept: List[ExecutionItem] = []
        for item in daily.items:
            key = _route_poi_key(item.name) or item.name
            duplicate_poi = _is_poi_item(item) and any(
                _same_poi_key(key, existing) for existing in poi_seen)
            if key in seen or duplicate_poi:
                replacement = next(
                    (name for name in candidates
                     if (_route_poi_key(name) or name) not in seen
                     and all(_route_poi_key(name) != _route_poi_key(kept_item.name)
                             for kept_item in kept)),
                    "",
                )
                if replacement:
                    item = _replace_with_candidate(item, replacement, constraints)
                elif len(daily.items) > 1:
                    continue
                else:
                    item = _free_item_for_day(daily.day)
                key = _route_poi_key(item.name) or item.name
            if key in seen:
                item = _free_item_for_day(daily.day)
                key = _route_poi_key(item.name) or item.name
            kept.append(item)
            seen.add(key)
            if _is_poi_item(item):
                poi_seen.add(key)
        if not kept:
            kept = [_free_item_for_day(daily.day)]
            seen.add(_route_poi_key(kept[0].name) or kept[0].name)
        kept = _insert_dining_item(kept, daily.day, constraints)
        daily.items = kept
        _sync_day_legs(daily)
        _normalize_day_times(daily)
    _upgrade_generic_dining(plans, constraints)
    _enforce_senior_execution(plans, constraints)
    return plans


def _upgrade_generic_dining(plans: List[DailyPlan], constraints: Dict[str, Any]) -> None:
    """模型自己写出的泛化餐饮名，统一替换为当地具体菜品。"""
    meals = constraints.get("food_meals") or []
    if not meals:
        return
    for daily in plans:
        for index, item in enumerate(daily.items):
            if not _is_dining_item(item):
                continue
            if "午餐与周边漫步" in item.name or "周边漫步" in item.name:
                daily.items[index] = _dining_item(daily.day, constraints)


def _derive_map_route(plans: List[DailyPlan]) -> List[str]:
    """优先覆盖全部命名景点；超过 9 个时每天取一个代表点，再补齐。"""
    all_names: List[str] = []
    for daily in sorted(plans, key=lambda item: item.day):
        for item in daily.items:
            if _is_free_activity(item) or _is_dining_item(item):
                continue
            name = str(item.name or "").strip()
            if name and name not in all_names:
                all_names.append(name)
    if len(all_names) <= 9:
        route = all_names
    else:
        route = []
        for daily in sorted(plans, key=lambda item: item.day):
            for item in daily.items:
                if _is_free_activity(item) or _is_dining_item(item):
                    continue
                name = re.sub(r"[（(][^）)]*[）)]", "", item.name).strip()
                if name and name not in route:
                    route.append(name)
                    break
        for name in all_names:
            if len(route) >= 9:
                break
            if name not in route:
                route.append(name)
    if len(route) < 2:
        for daily in plans:
            for item in daily.items:
                name = re.sub(r"[（(][^）)]*[）)]", "", item.name).strip()
                if name and name not in route:
                    route.append(name)
    if len(route) < 2 and route:
        route.append(route[0])
    return route[:9]


def _day_quality_metrics(days: List[DailyPlan]) -> Dict[str, int]:
    """轻量质量指标，用于判断修复候选是否比原计划更差。"""
    names = []
    generic_dining = 0
    for daily in days:
        for item in daily.items:
            if _is_dining_item(item):
                if "周边漫步" in item.name:
                    generic_dining += 1
                continue
            key = _route_poi_key(item.name)
            if key:
                names.append(key)
    duplicates = 0
    for index, key in enumerate(names):
        if any(_same_poi_key(key, other) for other in names[:index]):
            duplicates += 1
    chain = _time_chain_snapshot(SimpleNamespace(daily_plans=days))
    warnings = chain.get("warnings") or []
    return {
        "duplicates": duplicates,
        "generic_dining": generic_dining,
        "insufficient_transfer": sum(1 for w in warnings if "insufficient_transfer" in w),
        "time_inverted": sum(1 for w in warnings if "time_inverted" in w),
        "items": sum(len(d.items) for d in days),
    }


def _targeted_repair_days(
    previous: ScenePlan,
    scope: Dict[str, Any],
    call_llm_fn: Callable[..., Dict[str, Any]],
    user_input: str,
    constraints: Dict[str, Any],
    checklist: Dict[str, Any],
    feedback: str,
    model: Optional[str],
) -> tuple:
    """只重写 critic/校验指出的天数，其他天保持原样。"""
    plans = {daily.day: daily for daily in previous.daily_plans}
    targets = sorted(set(int(day) for day in (scope.get("days") or [])
                         if 1 <= int(day) <= 10))
    if not targets:
        return list(plans.values()), {"targeted_days": [], "targeted": False}
    used_names = {
        item.name for day, daily in plans.items() if day not in targets
        for item in daily.items
    }
    groups = []
    for day in targets:
        if groups and day == groups[-1][1] + 1:
            groups[-1] = (groups[-1][0], day)
        else:
            groups.append((day, day))
    for start_day, end_day in groups:
        result = _generate_daily_batch(
            call_llm_fn, user_input, start_day, end_day, constraints, checklist,
            feedback, model, used_names=set(used_names))
        data = result.get("data")
        if data is None:
            raise DeepPlanError(
                f"定向修复第{start_day}-{end_day}天失败：" + "；".join(result.get("errors") or ["空输出"]),
                code="executor_structured_output",
                details={"failure_reason": "executor_structured_output",
                         "errors": result.get("errors") or [], "batch": [start_day, end_day]},
            )
        aligned, missing = _align_batch(data.daily_plans, start_day, end_day)
        for plan in aligned:
            plans[plan.day] = plan
            used_names.update(item.name for item in plan.items)
        for day in missing:
            plans[day] = _deterministic_day(day, used_names, constraints)
    ordered = [plans[day] for day in sorted(plans)]
    ordered = _dedupe_plans(ordered, constraints)
    budget = _budget_context(constraints)
    limit = budget.get("limit")
    total_max = sum(float(getattr(daily, "cost_max", 0) or 0) for daily in ordered)
    if limit is not None and total_max > limit:
        raise RepairRejected(f"budget:{total_max:g}/{limit:g}")
    previous_targets = [daily for daily in previous.daily_plans if daily.day in targets]
    candidate_targets = [daily for daily in ordered if daily.day in targets]
    before = _day_quality_metrics(previous_targets)
    after = _day_quality_metrics(candidate_targets)
    if after["duplicates"] > before["duplicates"]:
        raise RepairRejected(f"duplicates:{after['duplicates']}>{before['duplicates']}")
    if after["insufficient_transfer"] > before["insufficient_transfer"]:
        raise RepairRejected(
            f"transfer:{after['insufficient_transfer']}>{before['insufficient_transfer']}")
    if after["time_inverted"] > before["time_inverted"]:
        raise RepairRejected(f"time_inverted:{after['time_inverted']}>{before['time_inverted']}")
    _apply_skeleton_themes(ordered, constraints)
    _apply_output_quality_fixes(ordered, constraints)
    return ordered, {"targeted_days": targets, "targeted": True,
                     "quality_before": before, "quality_after": after}


def _run_deep_graph(
    user_input: str,
    base_system: str,
    call_llm_fn: Callable[..., Dict[str, Any]],
    max_revisions: int,
    constraints: Dict[str, Any] = None,
    enrich_fn: Optional[Callable[[Any, Dict[str, Any]], Dict[str, Any]]] = None,
    on_event: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    cancel_event: Any = None,
    checkpointer: Any = None,
    plan_id: str = "",
    role_model_fn: Optional[Callable[..., Optional[str]]] = None,
) -> Dict[str, Any]:
    """在 LangGraph 规划主图上跑一次深度规划（planner→draft→enrich→validate→critic）。"""
    # LangGraph 只在真正执行复杂规划时导入，简单规划与服务启动不依赖它。
    from agent import plan_graph as pg

    constraints = dict(constraints or {})

    def _role_model(role: str, need_tools: bool = False) -> Optional[str]:
        if role_model_fn is None:
            return None
        try:
            return role_model_fn(role, need_tools)
        except Exception:  # noqa: BLE001 — 路由失败就用主模型，不影响正确性
            return None

    def planner_fn(state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        result = generate_structured(
            PlanChecklist,
            call_llm_fn,
            _planner_user_content(constraints),
            mode="prompt",
            skill_name="plan",
            extra_instruction=pg.planner_prompt_for_tests(),
            max_repair=0,
            llm_model=_role_model("planner"),
        )
        data = result.get("data")
        if data is None:
            return None
        return {"items": [item.model_dump() for item in data.items]}

    def draft_fn(state: Dict[str, Any]) -> Dict[str, Any]:
        feedback = str(state.get("feedback") or "").strip()
        checklist = state.get("checklist") or {}
        executor_model = _role_model("executor", True)
        scope = state.get("repair_scope") or {}
        previous_payload = state.get("plan")
        plans = sections = None
        daily_meta = sections_meta = {}
        repair_reverted = False
        if previous_payload is not None and (scope.get("days") or scope.get("sections")) \
                and state.get("revisions", 0) > 0:
            try:
                previous = pg_deps.plan_from_payload(previous_payload)
                plans, daily_meta = _targeted_repair_days(
                    previous, scope, call_llm_fn, user_input, constraints,
                    checklist, feedback, executor_model)
                sections, sections_meta = _generate_sections(
                    call_llm_fn, user_input, base_system, constraints, checklist,
                    plans, feedback, executor_model)
            except RepairRejected as exc:
                logger.warning("定向修复未准入，保留原有效计划: %s", exc)
                previous = pg_deps.plan_from_payload(previous_payload)
                plans = list(previous.daily_plans)
                sections = list(previous.sections)
                daily_meta = {"rejected": str(exc), "targeted": False}
                sections_meta = {"reused": True}
                repair_reverted = True
            except Exception as exc:  # noqa: BLE001 — 定向修复失败退回整份重写
                logger.warning("定向修复失败，退回完整重写: %s", exc)
                plans = sections = None
        if plans is None:
            plans, daily_meta = _generate_daily_plans(
                call_llm_fn, user_input, constraints, checklist, feedback, executor_model)
            sections, sections_meta = _generate_sections(
                call_llm_fn, user_input, base_system, constraints, checklist,
                plans, feedback, executor_model)
        try:
            plan = ScenePlan(
                sections=sections,
                daily_plans=plans,
                map_route=_derive_map_route(plans),
            )
        except Exception as exc:  # noqa: BLE001 — 合并校验失败按结构化失败处理
            return {"plan": None, "errors": [f"合并逐日/正文失败：{exc}"]}
        plan = enforce_capacity_free_days(plan, constraints)
        _enforce_senior_execution(plan.daily_plans, constraints)
        # 并行批次/去重/重排后做最后一次一致性收敛：交通段按最终活动顺序重建，
        # 地图路线从最终活动名重建，避免 map_route/leg 名称与活动脱节。
        for daily in plan.daily_plans:
            _sync_day_legs(daily)
        plan.map_route = _derive_map_route(plan.daily_plans)
        report = validate_executability(plan, constraints)
        report["generation"] = {"daily": daily_meta, "sections": sections_meta}
        return {"plan": plan, "report": report, "repair_reverted": repair_reverted}

    def critic_fn(state: Dict[str, Any]) -> Dict[str, Any]:
        payload = state.get("plan")
        try:
            plan = pg_deps.plan_from_payload(payload)
            draft_text = render_scene_plan(plan)
        except Exception:  # noqa: BLE001 — 渲染失败也允许审校基于结构化数据判断
            draft_text = json.dumps(payload, ensure_ascii=False)[:8000] if isinstance(payload, dict) else ""
        # critic 不只看正文，还要看到可核对的结构化事实，才能判断“价格/预算/来源是否冲突”。
        fact_lines = []
        for name, fact in list((constraints.get("ticket_facts") or {}).items())[:10]:
            if isinstance(fact, dict) and (fact.get("ticket") or fact.get("opening")):
                fact_lines.append(f"- {name}: 门票 {fact.get('ticket') or '?'}; "
                                  f"开放 {fact.get('opening') or '?'}; 来源 {fact.get('source') or '?'}")
        hotel_lines = []
        for hotel in (constraints.get("hotel_options") or [])[:6]:
            hotel_lines.append(f"- {hotel.get('name')}: ¥{hotel.get('price') or '?'}起, "
                               f"{hotel.get('star') or '酒店'}")
        budget = (state.get("report") or {}).get("budget") or {}
        facts_block = ""
        if fact_lines:
            facts_block += "\n\n## 门票事实表\n" + "\n".join(fact_lines)
        if hotel_lines:
            facts_block += "\n\n## 酒店候选\n" + "\n".join(hotel_lines)
        if budget:
            facts_block += ("\n\n## 预算校验\n" + json.dumps(budget, ensure_ascii=False))
        enrich = state.get("enrich_report") or {}
        if enrich:
            facts_block += ("\n\n## 交通回填结果（代码已执行）\n"
                            + json.dumps({k: enrich.get(k) for k in
                                          ("status", "attempted", "verified", "skipped", "mode", "reasons")},
                                         ensure_ascii=False))
        chain = (state.get("report") or {}).get("time_chain") or {}
        chain_text = _time_chain_prompt(chain)
        if chain_text:
            facts_block += "\n\n## 代码计算的时间链（以此为准）\n" + chain_text
        critic_extra = (
            _CRITIC_SUFFIX
            + "\n\n## 检查清单\n" + _checklist_text(state.get("checklist") or {})
            + facts_block
            + "\n\n## 规则目录\n" + plan_rules.constraints_prompt("deep")
            + "\n\n## 不要重复硬校验\n"
            "地图路线由代码从逐日计划自动生成，格式/数量/覆盖已由校验器保证；"
            "不要因地图路线格式、括号、覆盖天数判 false。"
            "只判断：事实与来源是否诚实、特殊人群措施是否具体、每日安排是否自洽、有无编造。"
            "\n\n## 严格性要求\n"
            "failed_checks 尽量使用具体错误码（如 day3.generic_dining、budget_near_limit）；"
            "交通段 verified 若是 enrich_report 中代码回填的结果，不得判为编造；"
            "活动时间与交通衔接以 time_chain 为准，不要凭正文自行推算重叠；"
            "判 false 时必须填写 repair_days（受影响天，1-10）和 repair_sections（受影响章节，1-10），"
            "能定位到具体天/章节就不要让系统整份重写；"
            "只有内容空泛、与事实表冲突、节奏明显不可执行、特殊人群措施空泛，才判 false。"
        )
        result = generate_structured(
            CritiqueResult,
            call_llm_fn,
            f"用户需求：{user_input}\n\n执行 Agent 草稿：\n{draft_text}",
            mode="tool",
            extra_instruction=critic_extra,
            max_repair=1,
            tool_name="submit_critique",
            llm_model=_role_model("critic", True),
        )
        data = result.get("data")
        if data is None:
            return {"pass": False, "failed_checks": ["critic_output_invalid"],
                    "feedback": "审校 Agent 未返回合法结构化结果", "parse_error": True,
                    "attempts": result.get("attempts", 0),
                    "errors": list(result.get("errors") or [])}
        if not data.passed:
            logger.warning("critic 拒绝：checks=%s feedback=%s",
                           data.failed_checks[:8], data.feedback[:500])
        return {
            "pass": bool(data.passed),
            "failed_checks": [str(item)[:80] for item in data.failed_checks if str(item).strip()],
            "feedback": data.feedback.strip(),
            "repair_scope": {
                "days": sorted({int(x) for x in data.repair_days if 1 <= int(x) <= 10}),
                "sections": sorted({int(x) for x in data.repair_sections if 1 <= int(x) <= 10}),
            },
            "attempts": result.get("attempts", 1),
        }

    pg_deps = pg.PlanGraphDeps(
        planner_fn=planner_fn,
        draft_fn=draft_fn,
        validate_fn=_validate_plan,
        critic_fn=critic_fn,
        render_fn=render_scene_plan,
        enrich_fn=enrich_fn,
        on_event=on_event,
        cancel_event=cancel_event,
        max_revisions=max_revisions,
        plan_to_payload=lambda plan: plan.model_dump(mode="json"),
        plan_from_payload=ScenePlan.model_validate,
    )
    graph = pg.build_plan_graph(pg_deps, checkpointer=checkpointer)
    result = pg.run_plan_graph(
        graph, user_input, base_system, constraints,
        thread_id=plan_id or None,
    )
    meta = result.get("meta") or {}
    if meta.get("parse_error") and not meta.get("passed", False):
        raise DeepPlanError("审校 Agent 未返回合法结构化结果", code="critic_output_invalid",
                            details=meta)
    if not result.get("reply"):
        raise DeepPlanError("深度规划返回空内容", code="empty_plan", details=meta)
    if meta.get("forced_finalize") or not meta.get("passed", False):
        errors = list((meta.get("execution_report") or {}).get("errors") or [])
        feedback = str(meta.get("last_feedback") or "审校未通过")
        if errors:
            feedback = plan_rules.explain_errors(errors)
        code = "constraint_validation" if errors else "critic_rejected"
        raise DeepPlanError("深度规划审校未通过：" + feedback[:300], code=code, details=meta)
    return {"reply": result["reply"], "blocked": False, "meta": meta}


def generate_deep_plan(
    messages: List[Dict[str, str]],
    call_llm_fn: Callable[..., Dict[str, Any]],
    plugin_context: str = "",
    session_id: str = "",
    max_revisions: int = 1,
    constraints: Dict[str, Any] = None,
    enrich_fn: Optional[Callable[[Any, Dict[str, Any]], Dict[str, Any]]] = None,
    on_event: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    cancel_event: Any = None,
    checkpointer: Any = None,
    plan_id: str = "",
    role_model_fn: Optional[Callable[..., Optional[str]]] = None,
) -> Dict[str, Any]:
    """运行带护栏的深度规划；硬拦截直接返回，质量失败抛出 DeepPlanError。

    plan_id 同时作为 LangGraph 的 thread_id：有 checkpointer 时可按它查状态/续跑。
    """
    if not messages:
        raise DeepPlanError("缺少规划消息")
    base_system = next((m.get("content", "") for m in messages if m.get("role") == "system"), "")
    user_input = str(messages[-1].get("content") or "").strip()
    if not user_input:
        raise DeepPlanError("缺少用户需求")

    graph_meta: Dict[str, Any] = {}

    def run_fn(effective_input: str) -> str:
        try:
            result = _run_deep_graph(
                effective_input, base_system, call_llm_fn, max_revisions,
                constraints=constraints, enrich_fn=enrich_fn, on_event=on_event,
                cancel_event=cancel_event, checkpointer=checkpointer, plan_id=plan_id,
                role_model_fn=role_model_fn,
            )
        except DeepPlanError as exc:
            graph_meta.update(exc.details)
            graph_meta["failure_reason"] = exc.code
            raise
        except Exception as exc:
            from agent.plan_graph import PlanCancelled, PlanGraphError
            if isinstance(exc, PlanCancelled):
                graph_meta.update({"cancelled": True, "failure_reason": "plan_cancelled"})
                return ""
            if isinstance(exc, PlanGraphError):
                graph_meta.update(exc.details)
                graph_meta["failure_reason"] = exc.code
                raise DeepPlanError(str(exc), code=exc.code, details=exc.details) from exc
            raise
        graph_meta.update(result.get("meta") or {})
        return result["reply"]

    guarded = GuardrailPipeline().run(
        user_input,
        run_fn,
        plugin_context=plugin_context,
        session_id=session_id,
    )
    guarded["meta"] = graph_meta
    return guarded
