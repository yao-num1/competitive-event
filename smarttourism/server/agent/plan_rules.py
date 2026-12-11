# -*- coding: utf-8 -*-
"""
SmartTourism · 规划规则目录（单一事实源）
==========================================
规划链路的「约束」此前散落在三处：app.build_scene_plan_messages 的 system prompt、
deep_plan 的章节标题与校验器、monkey 之外的修复提示。任何一处改了，另两处很容易漏改，
于是 prompt 要求「交通段」，校验器却只查「门票来源」。

本模块把这三类信息收进一张表：
  - 章节结构（sections）：渲染器、prompt、测试共用同一份；
  - 提示规则（PlanRule.prompt）：按 scope 渲染成 prompt 片段，不再手写第二份；
  - 错误目录（fix_hint）：校验器只产出错误码，由这里翻译成给模型/用户的修复建议。

同时提供两项「真实数据进入硬约束」的确定性检查（此前只写进 prompt、没有校验）：
  - 开放时间：opening 已核实且可解析时，计划时间必须落在开放窗口内；
  - 天气：实时天气推导出的约束，如果方案里没有对应措施，至少给出可见警告。

设计原则：纯逻辑、零网络、零新依赖；所有检查只做「能确定判断」的部分，
解析不了就跳过（宁可漏报，不可误杀），unknown 永远不等于通过。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

RULES_VERSION = "2026.11.1"

# ==================== 章节结构（唯一事实源） ====================

SECTION_NUMERALS: Tuple[str, ...] = (
    "一", "二", "三", "四", "五", "六", "七", "八", "九", "十",
)

SECTION_TITLES: Tuple[str, ...] = (
    "游客画像与需求冲突识别",
    "假设与数据来源说明",
    "个性化行程总览",
    "每日游玩+旅居+餐饮详细安排",
    "多人偏好平衡说明",
    "消费转化设计",
    "文创/伴手礼推荐",
    "三档预算方案",
    "异常与替代路线",
    "为什么这套方案比通用攻略更适合用户",
)

FINAL_SECTION = ("十一", "最终地图路线")


def sections_prompt() -> str:
    """渲染十一章输出结构（prompt / 测试 / 渲染器共用）。"""
    lines = [f"- {numeral}、{title}" for numeral, title in zip(SECTION_NUMERALS, SECTION_TITLES)]
    lines.append(f"- {FINAL_SECTION[0]}、{FINAL_SECTION[1]}")
    return "\n".join(lines)


def section_count() -> int:
    return len(SECTION_TITLES) + 1


# ==================== 规则表 ====================

@dataclass(frozen=True)
class PlanRule:
    """一条可渲染成 prompt、且能在校验器里找到对应错误码的规则。"""

    id: str
    title: str
    prompt: str
    scope: Tuple[str, ...] = ("deep", "legacy")
    fix: str = ""
    error_codes: Tuple[str, ...] = field(default_factory=tuple)


PLAN_RULES: Tuple[PlanRule, ...] = (
    PlanRule(
        id="R-PROFILE",
        title="画像与冲突识别",
        prompt="先做游客画像（同行关系/决策风格/预算/体力/兴趣冲突），多人同行必须说明每个人的需求在哪里被满足。",
        fix="补齐游客画像与多人偏好平衡说明。",
        error_codes=("city_mismatch", "scenario_weather_conflict"),
    ),
    PlanRule(
        id="R-SECTIONS",
        title="十一章完整输出",
        prompt="必须一次性完整输出全部十一个部分，禁止写到一半停笔、禁止用「同上/略」省略。",
        fix="补齐缺失章节，每章都要有独立内容。",
        error_codes=("section_missing", "empty_plan"),
    ),
    PlanRule(
        id="R-DATA",
        title="事实三态与来源",
        prompt=(
            "价格/时间/预约等动态事实必须标来源；查不到写「暂未核实」。"
            "无来源的精确值不得标 verified，缓存必须标缓存时间，上游不可用时不得给精确结论。"
        ),
        fix="为每个动态字段补来源，查不到就改为「暂未核实」。",
        error_codes=(
            "_source_missing", "_unknown_precise_value", "_unverified_precise_claim",
            "_source_unavailable", "unsourced_price_line", "_unknown_precise_duration",
            "_duration_missing",
        ),
    ),
    PlanRule(
        id="R-DAILY",
        title="逐日可执行",
        prompt=(
            "每一天都要给出当日路线；每个活动写明计划起止时间与游览时长；"
            "相邻活动之间逐段写明交通方式、耗时与费用；逐项写明门票、开放时间、预约及场次。"
        ),
        fix="补齐每日路线、活动时间、逐段交通与门票/开放时间/预约/场次。",
        error_codes=(
            "days_mismatch", "planned_time_invalid", "time_conflict", "duration_conflict",
            "transport_time_conflict", "transport_leg_count", "route_mismatch",
            "daily_route_missing", "transport_missing", "date_mismatch",
        ),
    ),
    PlanRule(
        id="R-ROUTE",
        title="POI 不重复",
        prompt="未经用户明确要求，同一 POI 全程只能出现一次；候选不足时减少每日活动数，不得循环复用。",
        fix="替换跨天重复的景点，候选不足时减少每日活动数。",
        error_codes=("route_same_day_duplicate", "route_duplicate_poi"),
    ),
    PlanRule(
        id="R-BUDGET",
        title="预算约束",
        prompt="每日费用给区间及来源说明；有明确总预算时必须给全程合计且不得超限。",
        fix="压缩超预算项目或提高预算区间说明。",
        error_codes=("budget_range_invalid", "budget_unknown_precise_value", "budget_source_missing",
                     "budget_exceeds", "budget_unknown"),
    ),
    PlanRule(
        id="R-SENIOR",
        title="银发执行措施",
        prompt=(
            "老人/银发场景每日给午休时间与地点、连续步行控制、代步方式及可撤项目；"
            "酒店往返交通未核实时不得默认回酒店午休。"
        ),
        fix="按天补午休地点与时间、步行控制、代步方式、可撤项目；酒店交通未核实就近休息。",
        error_codes=(
            "senior_rest_plan_missing", "senior_walking_plan_missing",
            "senior_hotel_rest_transport_missing", "senior_hotel_rest_transport_unverified",
            "senior_accessibility_missing", "senior_backup_missing", "senior_support_template",
            "senior_intensity_poi_count", "senior_intensity_item_duration",
            "senior_intensity_day_duration", "meal_missing", "special_support_missing",
        ),
    ),
    PlanRule(
        id="R-WHEEL",
        title="无障碍措施",
        prompt="轮椅/无障碍场景每个活动都要写具体设施（坡道/电梯/无障碍卫生间/接送），未核实保留 unknown。",
        fix="为每个活动补无障碍设施说明或标注未核实。",
        error_codes=("accessibility_missing",),
    ),
    PlanRule(
        id="R-CHILD",
        title="亲子措施",
        prompt="亲子/儿童场景写午休、儿童餐、防走失与室内备选。",
        fix="补亲子执行措施。",
        error_codes=("child_support_missing",),
    ),
    PlanRule(
        id="R-HEAT",
        title="高温措施",
        prompt="高温场景避开午间户外，安排遮阴、补水与室内备选。",
        fix="补高温执行措施。",
        error_codes=("heat_support_missing",),
    ),
    PlanRule(
        id="R-RAIN",
        title="降雨措施",
        prompt="持续降雨/暴雨场景准备雨具、防滑鞋、室内备选，避开积水与地质灾害路段。",
        fix="补降雨执行措施。",
        error_codes=("rain_support_missing",),
    ),
    PlanRule(
        id="R-MAP",
        title="地图路线",
        prompt="地图路线单行输出，只能包含真实可搜索地名，2-9 个，不得包含时间/预算/理由或城市名本身。",
        fix="把地图路线改成「地名A → 地名B」格式，只保留可搜索地名。",
        error_codes=("map_route_mismatch", "map_route"),
    ),
    PlanRule(
        id="R-OPENING",
        title="开放时间交叉校验",
        prompt="计划时间不代表已开放：开放时间已核实时，计划时段必须落在开放窗口内，否则调整时间或标注未核实。",
        fix="把活动时间移入已核实开放窗口，或把开放时间改为暂未核实。",
        error_codes=("opening_outside_verified_window",),
    ),
    PlanRule(
        id="R-WEATHER",
        title="实时天气约束",
        prompt="实时天气只适用于其日期；与目标日期不一致时说明不代表目标日期，并按预报给出条件式安排。",
        fix="按实时天气补对应措施，或说明该天气不代表目标日期。",
        error_codes=("weather_rain_unaddressed", "weather_heat_unaddressed"),
    ),
    PlanRule(
        id="R-TRANSPORT",
        title="交通耗时来源",
        prompt="交通耗时/费用优先使用地图实时规划；未核实时标 estimated/unknown，不得伪装 verified。",
        fix="用地图规划回填耗时，或把未核实耗时标为 estimated/unknown。",
        error_codes=("transport_unverified",),
    ),
    PlanRule(
        id="R-FORMAT",
        title="排版",
        prompt="禁止 Markdown 表格与 ---、===、*** 分隔线；用粗体标题 + • 列表组织内容。",
        fix="改用粗体标题 + 列表，去掉表格与分隔线。",
        error_codes=("format_table_forbidden",),
    ),
    PlanRule(
        id="R-REVISE",
        title="增量修改",
        prompt="收到修改意见时，保留未被触及的安排，只做增量调整，但输出仍是完整方案。",
        fix="保留原方案未触及部分，按意见做增量调整并输出完整方案。",
        error_codes=("revision_scope",),
    ),
    PlanRule(
        id="R-SKELETON",
        title="骨架落地",
        prompt="规划预处理骨架里的每日主题、预算区间与消费点必须在最终方案中体现并润色。",
        fix="把骨架中的每日主题与预算区间落进方案。",
        error_codes=("skeleton_ignored",),
    ),
)

_RULE_BY_ID: Dict[str, PlanRule] = {rule.id: rule for rule in PLAN_RULES}


def rule_ids() -> Tuple[str, ...]:
    return tuple(_RULE_BY_ID.keys())


def get_rule(rule_id: str) -> Optional[PlanRule]:
    return _RULE_BY_ID.get(str(rule_id or ""))


def constraints_prompt(scope: str = "deep") -> str:
    """按 scope 渲染硬约束清单（带稳定规则 id，便于 critic 直接引用）。"""
    lines = []
    for rule in PLAN_RULES:
        if scope in rule.scope:
            lines.append(f"- [{rule.id}] {rule.prompt}")
    return "\n".join(lines)


# ==================== 错误目录：错误码 → 修复建议 ====================

# 按「越具体越先匹配」排列；未命中时给通用建议，保证永远有可执行反馈。
_FIX_PATTERNS: Tuple[Tuple[str, str], ...] = (
    ("_unknown_precise", "未核实字段只能写「暂未核实」，不得给精确值。"),
    ("_unknown", "把不确定项标为「暂未核实」并给替代选项。"),
    ("_source_missing", "补上来源；查不到就写「暂未核实」。"),
    ("_source_unavailable", "上游数据不可用时不得发布已核实结论，改为暂未核实。"),
    ("_unverified_precise_claim", "AI 推断不能支撑「已核实」的精确值。"),
    ("route_duplicate_poi", "跨天重复的景点必须替换，候选不足就减少每日活动数。"),
    ("route_same_day_duplicate", "同一天不能重复出现同一景点。"),
    ("days_mismatch", "逐日计划必须与请求天数一致，不多不少。"),
    ("time_conflict", "后一个活动的开始时间必须晚于前一个的结束时间。"),
    ("duration_conflict", "游览时长不能超过计划时间窗口。"),
    ("transport_time_conflict", "两活动之间的移动时间必须留够，或调整开始时间。"),
    ("transport_leg_count", "相邻活动之间必须各有一条交通段。"),
    ("route_mismatch", "交通段的起点/终点必须与相邻活动名称完全一致。"),
    ("daily_route_missing", "每天都要写「当日路线：A → B」。"),
    ("transport_missing", "每天的交通行要写方式、耗时与费用。"),
    ("budget_exceeds", "压缩超预算项目，或把预算区间与说明改到限额内。"),
    ("budget_range_invalid", "每日费用上限不能小于下限。"),
    ("budget_source_missing", "每日费用要带来源或说明是参考区间。"),
    ("senior_rest_plan_missing", "银发场景每天要写午休时间与地点。"),
    ("senior_walking_plan_missing", "写清连续步行控制（分钟数）与代步方式。"),
    ("senior_hotel_rest_transport_missing", "回酒店午休必须写已核实的往返方式与耗时，否则就近休息。"),
    ("senior_hotel_rest_transport_unverified", "酒店往返交通未核实，改为就近休息。"),
    ("senior_accessibility_missing", "每个景点补台阶/坡道/电梯/休息区说明。"),
    ("senior_backup_missing", "补「体力不足时取消/改为」的可撤安排。"),
    ("senior_support_template", "每天的措施要针对当天景点，不能套同一段模板。"),
    ("senior_intensity", "降低每日景点数/单点时长/全天总时长。"),
    ("meal_missing", "银发场景要写午餐或正餐安排。"),
    ("special_support_missing", "特殊人群每天都要写具体执行措施，不能只写原则。"),
    ("accessibility_missing", "轮椅场景每个活动都要写无障碍设施。"),
    ("child_support_missing", "亲子场景补儿童餐、防走失与室内备选。"),
    ("heat_support_missing", "高温场景补遮阴、补水、避开午间户外。"),
    ("rain_support_missing", "降雨场景补雨具、防滑、室内备选。"),
    ("map_route_mismatch", "地图路线的每个点都必须来自活动名称。"),
    ("map_route", "地图路线要 2-9 个可搜索地名，单行输出。"),
    ("opening_outside_verified_window", "计划时间落到已核实开放窗口之外，调整时间或改暂未核实。"),
    ("weather_rain_unaddressed", "按实时降雨补雨具/防滑/室内备选。"),
    ("weather_heat_unaddressed", "按实时高温补遮阳/补水/室内备选。"),
    ("unsourced_price_line", "精确价格必须带来源，否则改成参考区间。"),
    ("city_mismatch", "方案正文必须出现目的地城市名。"),
    ("scenario_weather_conflict", "用户场景与天气描述冲突，按用户场景改写。"),
    ("empty_plan", "生成内容为空，需要重新完整输出十一章。"),
    ("format_table_forbidden", "去掉 Markdown 表格与分隔线，改用粗体标题 + 列表。"),
)


def fix_hint(code: str) -> str:
    """错误码 → 可执行修复建议；永远返回非空字符串。"""
    text = str(code or "")
    for pattern, hint in _FIX_PATTERNS:
        if pattern in text:
            return hint
    return "按该错误所在字段的具体要求修正后重新输出。"


def explain_errors(errors: Sequence[str], limit: int = 12) -> str:
    """把错误码列表翻译成模型可执行的反馈（同类问题只解释一次）。"""
    lines: List[str] = []
    seen = set()
    for code in errors:
        hint = fix_hint(code)
        if hint in seen:
            continue
        seen.add(hint)
        lines.append(hint)
        if len(lines) >= limit:
            break
    return "；".join(lines)


# ==================== 时钟 / 开放窗口 ====================

_CLOCK_RE = re.compile(r"(?:[01]?\d|2[0-3])[:：][0-5]\d")
_WINDOW_RE = re.compile(
    r"([01]?\d|2[0-3])[:：]([0-5]\d)\s*(?:-|~|～|—|–|至|到)\s*"
    r"([01]?\d|2[0-3])[:：]([0-5]\d)"
)


def clock_minutes(value: Any) -> Optional[int]:
    """把 HH:MM 解析成当日分钟数；非标准格式返回 None（不猜）。"""
    match = re.fullmatch(r"\s*([01]?\d|2[0-3])[:：]([0-5]\d)\s*", str(value or ""))
    if not match:
        return None
    return int(match.group(1)) * 60 + int(match.group(2))


def parse_open_window(value: Any) -> Optional[Tuple[int, int]]:
    """解析开放时间窗口，支持 09:00-17:30 / 09:00~17:30 / 全天 等形式。

    返回 (open_min, close_min)；跨夜窗口（如 18:00-02:00）把 close 加 24h。
    解析不了返回 None —— 校验器据此跳过，绝不把「看不懂」判成「违规」。
    """
    text = str(value or "").strip()
    if not text:
        return None
    if re.search(r"全天|24\s*小时|通宵", text):
        return 0, 24 * 60
    match = _WINDOW_RE.search(text)
    if not match:
        return None
    open_h, open_m, close_h, close_m = (int(part) for part in match.groups())
    start, end = open_h * 60 + open_m, close_h * 60 + close_m
    if end <= start:
        end += 24 * 60
    return start, end


def in_open_window(window: Tuple[int, int], start: Optional[int], end: Optional[int]) -> Optional[bool]:
    """判断计划时段是否落在窗口内；时间无效返回 None。"""
    if start is None or end is None or window is None:
        return None
    open_min, close_min = window
    if end <= start:
        end += 24 * 60
    # 允许活动从开放前一小时内开始？不：严格包含，避免鼓励「早到」式解释。
    return open_min <= start and end <= close_min


# ==================== 天气软约束 ====================

_WEATHER_RULES: Tuple[Tuple[str, str, str], ...] = (
    # (关键词, 约束标记, 应出现的措施关键词)
    ("暴雨", "降雨", r"雨具|防滑|室内备选|积水"),
    ("强降雨", "降雨", r"雨具|防滑|室内备选|积水"),
    ("持续降雨", "降雨", r"雨具|防滑|室内备选|积水"),
    ("雷阵雨", "降雨", r"雨具|防滑|室内备选"),
    ("小雨", "降雨", r"雨具|防滑|室内备选"),
    ("中雨", "降雨", r"雨具|防滑|室内备选"),
    ("高温", "高温", r"遮阴|遮阳|补水|避开午间|室内备选"),
    ("酷热", "高温", r"遮阴|遮阳|补水|避开午间|室内备选"),
)


def weather_flags_from_text(text: Any, temperature_c: Optional[float] = None) -> List[str]:
    """从天气文本/温度推导约束标记（高温/降雨），仅用于软约束与提示。"""
    raw = str(text or "")
    flags: List[str] = []
    for keyword, flag, _ in _WEATHER_RULES:
        if keyword in raw and flag not in flags:
            flags.append(flag)
    if temperature_c is not None:
        try:
            if float(temperature_c) >= 35 and "高温" not in flags:
                flags.append("高温")
        except (TypeError, ValueError):
            pass
    return flags


def weather_measure_gap(flag: str, text: Any) -> bool:
    """该天气标记在文本里是否缺少对应措施；flag 未登记时返回 False。"""
    patterns = {flag_name: pattern for _, flag_name, pattern in _WEATHER_RULES}
    pattern = patterns.get(str(flag or ""))
    if not pattern:
        return False
    return not re.search(pattern, str(text or ""))


# ==================== 计划文本 / 特殊需求归一化 ====================

_SPECIAL_KEYS = ("special_needs", "scenario", "relationship", "travelers")


def effective_special_text(data: Dict[str, Any]) -> str:
    """用户特殊需求 + 实时天气推导标记；两者都参与校验，但天气只加「软」约束。"""
    base = " ".join(str((data or {}).get(key) or "") for key in _SPECIAL_KEYS)
    flags = (data or {}).get("weather_flags") or []
    if flags:
        base += " " + " ".join(str(flag) for flag in flags)
    return base.strip()


def plan_text(plan: Any) -> str:
    """把结构化计划拼成可做关键词检查的文本（不做渲染，避免循环依赖）。"""
    parts: List[str] = []
    for section in getattr(plan, "sections", []) or []:
        parts.extend(str(item) for item in (getattr(section, "items", []) or []))
    for daily in getattr(plan, "daily_plans", []) or []:
        parts.append(str(getattr(daily, "special_support", "") or ""))
        parts.append(str(getattr(daily, "theme", "") or ""))
        for item in getattr(daily, "items", []) or []:
            parts.append(str(getattr(item, "name", "") or ""))
            parts.append(str(getattr(item, "accessibility", "") or ""))
            parts.append(str(getattr(item, "backup", "") or ""))
    return " ".join(parts)


# ==================== 新增确定性检查 ====================

def opening_window_errors(plan: Any) -> List[str]:
    """开放时间已核实且可解析时，计划时段必须落在窗口内。

    只检查 verified；estimated/unknown 一律跳过——unknown 由既有三态规则处理，
    这里不重复判错，避免一个未核实字段被罚两次。
    """
    errors: List[str] = []
    for daily in getattr(plan, "daily_plans", []) or []:
        for index, item in enumerate(getattr(daily, "items", []) or [], 1):
            opening = getattr(item, "opening", None)
            if opening is None or getattr(opening, "status", "") != "verified":
                continue
            window = parse_open_window(getattr(opening, "value", ""))
            if window is None:
                continue
            start = clock_minutes(getattr(item, "planned_start", ""))
            end = clock_minutes(getattr(item, "planned_end", ""))
            inside = in_open_window(window, start, end)
            if inside is False:
                errors.append(
                    f"day{getattr(daily, 'day', '?')}.item{index}.opening_outside_verified_window"
                )
    return errors


def weather_gap_warnings(plan: Any, data: Dict[str, Any]) -> List[str]:
    """天气推导出的约束在方案里找不到对应措施时给可见警告（不阻断发布）。"""
    flags = list((data or {}).get("weather_flags") or []) + list(
        (data or {}).get("weather_flags_soft") or [])
    if not flags:
        return []
    text = plan_text(plan)
    warnings: List[str] = []
    for flag in flags:
        if weather_measure_gap(flag, text):
            warnings.append(f"weather_{'rain' if flag == '降雨' else 'heat'}_unaddressed")
    return warnings


def extra_constraint_report(plan: Any, data: Dict[str, Any]) -> Dict[str, List[str]]:
    """供 deep_plan.validate_executability 合并：新增硬错误 + 软警告。"""
    data = data or {}
    return {
        "errors": opening_window_errors(plan),
        "warnings": weather_gap_warnings(plan, data),
    }


# ==================== 自检 ====================

def _self_check() -> None:
    """模块级低成本自检：规则 id 唯一、章节数一致、错误目录可用。"""
    ids = [rule.id for rule in PLAN_RULES]
    assert len(ids) == len(set(ids)), "规则 id 必须唯一"
    assert section_count() == 11, "章节数必须为 11"
    assert len(SECTION_TITLES) == len(SECTION_NUMERALS)
    for code in ("day1.item1.ticket_source_missing", "days_mismatch:第2天",
                 "route_duplicate_poi:西湖@day1/day2", "budget_exceeds:1/2"):
        assert fix_hint(code), code


_self_check()
