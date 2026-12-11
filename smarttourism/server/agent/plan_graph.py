# -*- coding: utf-8 -*-
"""
SmartTourism · 规划主图（LangGraph）
=====================================
把「复杂行程」从 multi_agent 的 planner→executor→critic 三节点，升级为一条可观测、
可中断、可校验的规划流水线：

    START → planner → draft → enrich → validate ──(有硬错误且还能改)──→ repair
                        ▲                       │                         │
                        └───────────────────────┴──(无硬错误)──→ critic ──┘
                                                                  │
                                                    (通过/超限/审校异常) → finalize → END

各节点职责（全部依赖注入，可离线 mock）：
  planner   产出结构化「检查清单」（规则 id + 必须覆盖的要点），而不是一段散文；
  draft     结构化生成 ScenePlan（执行器仍可调用工具/结构化输出）；
  enrich    确定性数据增强（高德路径回填交通耗时等），不调模型；
  validate  代码硬校验（规则目录），有错误直接回炉，不浪费模型判断；
  critic    独立审校（可换便宜模型），只判语义与覆盖，输出规则 id 级失败项；
  repair    把错误翻译成可执行反馈，回到 draft；
  finalize  渲染十一章、汇总 passed/失败原因/耗时/token 与结构化计划。

为什么用 LangGraph 而不是手写循环：
  - 条件边把「校验失败→修复→再审」的分支画清楚，回炉次数是图上的一条边而不是隐式计数；
  - 节点级事件（on_event）天然可映射成 SSE，前端能看到「正在审校/正在修复」而不是干等；
  - checkpointer 可按 plan_id 保存状态，进程内可查、可续跑；
  - 单测可以只换注入函数，不需要网络和真实模型。
"""

from __future__ import annotations

import logging
import operator
import threading
import time
from dataclasses import dataclass, field
from typing import Annotated, Any, Callable, Dict, List, Optional, TypedDict

from langgraph.graph import StateGraph, START, END

from agent import plan_rules
from agent.plan_rules import explain_errors

logger = logging.getLogger("agent.plan_graph")


class PlanGraphError(RuntimeError):
    """规划图内部的可识别失败；由 deep_plan 映射成 DeepPlanError。"""

    def __init__(self, message: str, code: str = "plan_graph_failed", details: Dict[str, Any] = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


class PlanCancelled(PlanGraphError):
    """用户停止/超时取消；不是质量失败，调用方应静默回退而不是报错。"""

    def __init__(self, message: str = "规划已取消"):
        super().__init__(message, code="plan_cancelled")


class PlanState(TypedDict, total=False):
    input: str
    base_system: str
    constraints: Dict[str, Any]
    checklist: Dict[str, Any]
    plan: Any                      # ScenePlan（不参与序列化时可为 None）
    report: Dict[str, Any]
    feedback: str
    critique: Dict[str, Any]
    revisions: int
    quality_revisions: int
    repair_scope: Dict[str, List[int]]
    repair_reverted: bool
    fallback_plan: Any
    fallback_report: Dict[str, Any]
    reply: str
    meta: Dict[str, Any]
    enrich_report: Dict[str, Any]
    trace: Annotated[List[Dict[str, Any]], operator.add]


@dataclass
class PlanGraphDeps:
    """规划图的依赖注入集合；生产由 deep_plan 装配，测试可全部 mock。"""

    planner_fn: Callable[[PlanState], Dict[str, Any]]
    draft_fn: Callable[[PlanState], Dict[str, Any]]
    validate_fn: Callable[[Any, Dict[str, Any]], Dict[str, Any]]
    critic_fn: Callable[[PlanState], Dict[str, Any]]
    render_fn: Callable[[Any], str]
    enrich_fn: Optional[Callable[[Any, Dict[str, Any]], Dict[str, Any]]] = None
    on_event: Optional[Callable[[str, Dict[str, Any]], None]] = None
    cancel_event: Optional[threading.Event] = None
    max_revisions: int = 1
    max_checklist_keywords: int = 5
    # 状态里的计划默认按「可序列化载荷」保存，避免 checkpointer 序列化 Pydantic 类型；
    # 单测/无 checkpointer 时保持恒等转换，组件之间仍可传对象。
    plan_to_payload: Callable[[Any], Any] = lambda plan: plan
    plan_from_payload: Callable[[Any], Any] = lambda payload: payload


def _emit(deps: PlanGraphDeps, node: str, payload: Dict[str, Any]) -> None:
    if deps.on_event is None:
        return
    try:
        deps.on_event(node, payload)
    except Exception as exc:  # noqa: BLE001 — 观测永远不拖垮主链路
        logger.debug("plan event hook failed: %s", exc)


def _check_cancel(deps: PlanGraphDeps) -> None:
    if deps.cancel_event is not None and deps.cancel_event.is_set():
        raise PlanCancelled()


def _trace(node: str, started: float, **fields) -> Dict[str, Any]:
    entry = {"node": node, "latency_ms": round((time.monotonic() - started) * 1000)}
    entry.update(fields)
    return entry


def normalize_checklist(raw: Any, max_keywords: int = 5) -> Dict[str, Any]:
    """清洗 planner 输出：只保留已知规则 id，关键词限量去重。

    未知 id 不报错（模型可能自造编号），直接丢弃；有效条目少于 1 时返回空清单，
    由调用方回退到「规则目录 + 骨架」的确定性清单。
    """
    items: List[Dict[str, Any]] = []
    raw_items = raw.get("items") if isinstance(raw, dict) else None
    for entry in raw_items or []:
        if not isinstance(entry, dict):
            continue
        rule = plan_rules.get_rule(str(entry.get("rule_id") or ""))
        if rule is None:
            continue
        requirement = str(entry.get("requirement") or rule.title).strip()[:160]
        keywords: List[str] = []
        for keyword in entry.get("keywords") or []:
            text = str(keyword).strip()[:20]
            if text and text not in keywords:
                keywords.append(text)
            if len(keywords) >= max(1, max_keywords):
                break
        items.append({"rule_id": rule.id, "requirement": requirement, "keywords": keywords})
    return {"items": items, "source": "llm" if items else "empty"}


def fallback_checklist(ctx: Dict[str, Any] = None) -> Dict[str, Any]:
    """无 LLM 清单时的确定性清单：规则目录 + 骨架里的每日主题。"""
    ctx = ctx or {}
    items = []
    for rule in plan_rules.PLAN_RULES:
        if rule.id in ("R-FORMAT", "R-REVISE", "R-SKELETON"):
            continue
        items.append({"rule_id": rule.id, "requirement": rule.title, "keywords": []})
    schedule = ((ctx.get("plan_skeleton") or {}).get("schedule") or [])
    for entry in schedule[:10]:
        theme = str(entry.get("theme") or "").strip()
        if theme:
            items.append({"rule_id": "R-SKELETON", "requirement": f"覆盖骨架主题：{theme}",
                          "keywords": [theme]})
    return {"items": items, "source": "fallback"}


def checklist_coverage(plan: Any, checklist: Dict[str, Any]) -> Dict[str, List[str]]:
    """用关键词做确定性覆盖检查；只作为可见指标，不阻断发布。"""
    text = plan_rules.plan_text(plan)
    covered, uncovered = [], []
    for item in (checklist or {}).get("items") or []:
        keywords = [str(word) for word in item.get("keywords") or [] if str(word).strip()]
        if not keywords:
            continue
        if any(word in text for word in keywords):
            covered.append(item.get("rule_id"))
        else:
            uncovered.append(f"{item.get('rule_id')}:{'|'.join(keywords[:2])}")
    return {"covered": covered, "uncovered": uncovered}


def _planner_prompt(checklist: Dict[str, Any] = None) -> str:
    lines = ["[ROLE:planner]",
             "你是文旅行程的规划 Agent。把用户需求拆成一份可核对的检查清单（checklist），",
             "只输出 JSON：{\"items\":[{\"rule_id\":\"R-XXX\",\"requirement\":\"要做到什么\",\"keywords\":[\"可核对关键词\"]}]}。",
             "rule_id 只能从下列规则里选；keywords 是最终方案正文里应出现的地点/措施关键词，1-3 个即可。",
             "规则清单："]
    lines.extend(f"- {rule.id}: {rule.title}" for rule in plan_rules.PLAN_RULES)
    lines.append("控制在 12 条以内，不要输出 JSON 以外的内容。")
    return "\n".join(lines)


def _repair_scope(texts: List[str]) -> Dict[str, List[int]]:
    """从失败码/反馈中提取受影响的天与章节，供 draft 做定向重写。"""
    import re
    days, sections = set(), set()
    for raw in texts or []:
        text = str(raw)
        for value in re.findall(r"day\s*(\d+)", text, re.I):
            days.add(int(value))
        for value in re.findall(r"\bd\s*(\d+)\b", text, re.I):
            days.add(int(value))
        for value in re.findall(r"第\s*(\d+)\s*天", text):
            days.add(int(value))
        for value in re.findall(r"section\s*(\d+)", text, re.I):
            sections.add(int(value))
        for value in re.findall(r"第\s*(\d+)\s*章", text):
            sections.add(int(value))
        if "budget" in text.lower() or "预算" in text:
            sections.add(8)
    return {"days": sorted(d for d in days if 1 <= d <= 10),
            "sections": sorted(s for s in sections if 1 <= s <= 10)}


def build_plan_graph(deps: PlanGraphDeps, checkpointer: Any = None):
    """构造并编译规划图；checkpointer 传入后可按 thread_id 保存/续跑。"""

    def planner_node(state: PlanState) -> Dict[str, Any]:
        started = time.monotonic()
        _check_cancel(deps)
        try:
            raw = deps.planner_fn(state) if deps.planner_fn else None
        except PlanCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 — 规划失败不致命，回退确定性清单
            logger.warning("planner 失败，回退确定性清单: %s", exc)
            raw = None
        checklist = normalize_checklist(raw)
        if not checklist["items"]:
            checklist = fallback_checklist(state.get("constraints") or {})
        _emit(deps, "planner", {"source": checklist.get("source"),
                                "items": len(checklist["items"])})
        return {
            "checklist": checklist,
            "revisions": 0,
            "trace": [_trace("planner", started, items=len(checklist["items"]),
                             source=checklist.get("source"))],
        }

    def draft_node(state: PlanState) -> Dict[str, Any]:
        started = time.monotonic()
        _check_cancel(deps)
        result = deps.draft_fn(state) or {}
        plan = result.get("plan")
        if plan is None:
            raise PlanGraphError(
                "结构化行程生成失败：" + str(result.get("error") or "结构化输出为空"),
                code="executor_structured_output",
                details={"failure_reason": "executor_structured_output",
                         "errors": list(result.get("errors") or [])},
            )
        revisions = state.get("revisions", 0) + (1 if state.get("plan") is not None else 0)
        _emit(deps, "draft", {"revision": revisions, "days": len(getattr(plan, "daily_plans", []) or [])})
        update = {
            "plan": deps.plan_to_payload(plan),
            "report": dict(result.get("report") or {}),
            "revisions": revisions,
            "trace": [_trace("draft", started, revision=revisions,
                             days=len(getattr(plan, "daily_plans", []) or []))],
        }
        if result.get("repair_reverted"):
            update["repair_reverted"] = True
        return update

    def enrich_node(state: PlanState) -> Dict[str, Any]:
        started = time.monotonic()
        _check_cancel(deps)
        plan = state.get("plan")
        if plan is None or deps.enrich_fn is None:
            return {"trace": [_trace("enrich", started, status="skipped")]}
        try:
            model = deps.plan_from_payload(plan)
            enriched = deps.enrich_fn(model, state.get("constraints") or {}) or {}
            plan = deps.plan_to_payload(enriched.get("plan", model))
            report = dict(enriched.get("report") or {})
        except PlanCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 — 增强失败不改变方案，只留痕
            logger.warning("enrich 失败，保留原计划: %s", exc)
            report = {"status": "error", "error": str(exc)[:200]}
        _emit(deps, "enrich", {"status": report.get("status"),
                               "verified": report.get("verified", 0)})
        return {
            "plan": plan,
            "enrich_report": report,
            "trace": [_trace("enrich", started, status=report.get("status"),
                             verified=report.get("verified", 0))],
        }

    def validate_node(state: PlanState) -> Dict[str, Any]:
        started = time.monotonic()
        _check_cancel(deps)
        model = deps.plan_from_payload(state.get("plan"))
        report = deps.validate_fn(model, state.get("constraints") or {})
        errors = list(report.get("errors") or [])
        _emit(deps, "validate", {"status": report.get("status"),
                                 "errors": errors[:8], "error_count": len(errors)})
        update = {
            "report": report,
            "trace": [_trace("validate", started, status=report.get("status"),
                             errors=len(errors))],
        }
        if not errors:
            # 记录最近一次硬校验通过的计划；后续修复失败时回退到它，而不是退回 legacy。
            update["fallback_plan"] = state.get("plan")
            update["fallback_report"] = report
        return update

    def route_after_validate(state: PlanState) -> str:
        errors = (state.get("report") or {}).get("errors") or []
        if not errors:
            return "critic"
        if state.get("revisions", 0) < deps.max_revisions:
            return "repair"
        return "finalize"

    def repair_node(state: PlanState) -> Dict[str, Any]:
        started = time.monotonic()
        _check_cancel(deps)
        report = state.get("report") or {}
        critique = state.get("critique") or {}
        errors = list(report.get("errors") or [])
        feedback = str(critique.get("feedback") or "").strip()
        if errors:
            hint = explain_errors(errors)
            feedback = (feedback + "；" if feedback else "") + hint
        if not feedback:
            feedback = str(critique.get("feedback") or "按检查清单补全内容")
        quality_repair = bool(critique) and not errors and not critique.get("pass")
        quality_revisions = state.get("quality_revisions", 0) + (1 if quality_repair else 0)
        scope_texts = list(errors) + list(critique.get("failed_checks") or [])
        if feedback:
            scope_texts.append(feedback)
        derived = _repair_scope(scope_texts)
        supplied = critique.get("repair_scope") or {}
        scope = {
            "days": sorted({int(x) for x in (list(supplied.get("days") or []) + derived["days"])
                            if 1 <= int(x) <= 10}),
            "sections": sorted({int(x) for x in (list(supplied.get("sections") or []) + derived["sections"])
                                if 1 <= int(x) <= 10}),
        }
        _emit(deps, "repair", {"revision": state.get("revisions", 0) + 1,
                               "quality_revision": quality_revisions,
                               "scope": scope,
                               "feedback": feedback[:160]})
        return {
            "feedback": feedback,
            "quality_revisions": quality_revisions,
            "repair_scope": scope,
            "trace": [_trace("repair", started, revision=state.get("revisions", 0) + 1,
                             quality_revision=quality_revisions,
                             feedback_chars=len(feedback))],
        }

    def critic_node(state: PlanState) -> Dict[str, Any]:
        started = time.monotonic()
        _check_cancel(deps)
        try:
            critique = deps.critic_fn(state) or {}
        except PlanCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 — 审校异常按「未通过」处理，不放行
            critique = {"pass": False, "failed_checks": ["critic_output_invalid"],
                        "feedback": f"审校异常：{exc}", "parse_error": True}
        critique = dict(critique)
        critique.setdefault("pass", False)
        _emit(deps, "critic", {"pass": bool(critique.get("pass")),
                               "failed_checks": list(critique.get("failed_checks") or [])[:8],
                               "parse_error": bool(critique.get("parse_error"))})
        return {
            "critique": critique,
            "trace": [_trace("critic", started, passed=bool(critique.get("pass")),
                             parse_error=bool(critique.get("parse_error")))],
        }

    def route_after_critic(state: PlanState) -> str:
        critique = state.get("critique") or {}
        if critique.get("parse_error") or critique.get("pass", False):
            return "finalize"
        # 硬校验已通过时，给 critic 一次独立的质量修复机会；只允许一次，
        # 避免“审校不满意→整份重写”的无限循环。修复后再失败则进入 advisory。
        if critique.get("failed_checks") and state.get("quality_revisions", 0) < 1:
            return "repair"
        return "finalize"

    def finalize_node(state: PlanState) -> Dict[str, Any]:
        started = time.monotonic()
        payload = state.get("plan")
        plan = deps.plan_from_payload(payload) if payload is not None else None
        report = dict(state.get("report") or {})
        critique = state.get("critique") or {}
        errors = list(report.get("errors") or [])
        repair_reverted = bool(state.get("repair_reverted"))
        if errors and state.get("fallback_plan") is not None and state.get("revisions", 0) > 0:
            payload = state.get("fallback_plan")
            plan = deps.plan_from_payload(payload)
            report = dict(state.get("fallback_report") or {})
            errors = list(report.get("errors") or [])
            repair_reverted = True
        forced = bool(errors) and state.get("revisions", 0) >= deps.max_revisions \
            and not critique.get("pass", False)
        reply = ""
        render_error = ""
        if plan is not None:
            try:
                reply = deps.render_fn(plan) or ""
            except Exception as exc:  # noqa: BLE001
                render_error = str(exc)[:200]
        parse_error = bool(critique.get("parse_error"))
        critic_passed = bool(critique.get("pass", False))
        # 有回炉预算时，critic 是「质量建议」而不是发布闸门：硬校验已通过的结构化计划
        # 不应因为审校的措辞/覆盖类意见回退到 legacy 兜底；无回炉预算时仍严格阻断。
        critic_blocking = deps.max_revisions <= 0
        hard_ok = not errors and bool(reply)
        # 审校输出损坏不应丢掉一个已通过硬校验的完整计划；降级为 advisory，
        # 否则一次 JSON 解析失败就会把整份计划退回 legacy。
        critic_advisory = (not critic_passed or parse_error) and not critic_blocking and hard_ok
        if errors:
            failure_reason = "constraint_validation"
        elif not reply:
            failure_reason = "empty_plan"
        elif not critic_passed and critic_blocking and not parse_error:
            failure_reason = "critic_rejected"
        else:
            failure_reason = ""
        passed = hard_ok and (critic_passed or not critic_blocking or parse_error)
        coverage = checklist_coverage(plan, state.get("checklist") or {}) if plan is not None else {}
        enrich_report = dict(state.get("enrich_report") or {})
        finalize_entry = _trace("finalize", started, passed=passed)
        trace = list(state.get("trace") or []) + [finalize_entry]
        timings: Dict[str, int] = {}
        for entry in trace:
            node = str(entry.get("node") or "")
            timings[node] = timings.get(node, 0) + int(entry.get("latency_ms") or 0)
        if hasattr(plan, "model_dump"):
            plan_json = plan.model_dump(mode="json")
        elif isinstance(payload, dict):
            plan_json = payload
        else:
            plan_json = None
        meta = {
            "passed": passed,
            "forced_finalize": forced,
            "failure_reason": failure_reason,
            "render_error": render_error,
            "critic_passed": critic_passed,
            "critic_advisory": critic_advisory,
            "revisions": state.get("revisions", 0),
            "failed_checks": list(critique.get("failed_checks") or []),
            "repair_reverted": repair_reverted,
            "last_feedback": str(critique.get("feedback") or "")[:600],
            "parse_error": parse_error,
            "critic_attempts": critique.get("attempts", 0),
            "execution_report": report,
            "checklist": state.get("checklist") or {},
            "checklist_coverage": coverage,
            "enrich_report": enrich_report,
            "route_verification": enrich_report,
            "node_timings": timings,
            "rules_version": plan_rules.RULES_VERSION,
            "plan_json": plan_json,
            "trace": trace,
        }
        _emit(deps, "finalize", {"passed": passed, "failure_reason": failure_reason,
                                 "revisions": state.get("revisions", 0)})
        return {
            "reply": reply,
            "meta": meta,
            "trace": [finalize_entry],
        }

    builder = StateGraph(PlanState)
    builder.add_node("planner", planner_node)
    builder.add_node("draft", draft_node)
    builder.add_node("enrich", enrich_node)
    builder.add_node("validate", validate_node)
    builder.add_node("repair", repair_node)
    builder.add_node("critic", critic_node)
    builder.add_node("finalize", finalize_node)

    builder.add_edge(START, "planner")
    builder.add_edge("planner", "draft")
    builder.add_edge("draft", "enrich")
    builder.add_edge("enrich", "validate")
    builder.add_conditional_edges("validate", route_after_validate,
                                  {"critic": "critic", "repair": "repair", "finalize": "finalize"})
    builder.add_edge("repair", "draft")
    builder.add_conditional_edges("critic", route_after_critic,
                                  {"repair": "repair", "finalize": "finalize"})
    builder.add_edge("finalize", END)
    return builder.compile(checkpointer=checkpointer)


def run_plan_graph(graph: Any, input_text: str, base_system: str = "",
                   constraints: Dict[str, Any] = None, thread_id: str = None) -> Dict[str, Any]:
    """运行规划图并返回 {reply, meta, trace}；取消抛 PlanCancelled。"""
    init: PlanState = {
        "input": input_text,
        "base_system": base_system,
        "constraints": dict(constraints or {}),
        "revisions": 0,
        "trace": [],
    }
    config = {"configurable": {"thread_id": thread_id}} if thread_id else None
    final = graph.invoke(init, config=config) if config else graph.invoke(init)
    return {
        "reply": final.get("reply", ""),
        "meta": final.get("meta", {}),
        "trace": final.get("trace", []),
    }


_CHECKPOINTER = None
_CHECKPOINTER_LOCK = threading.Lock()


def get_plan_checkpointer():
    """进程级共享 checkpointer（内存版）；开启前请评估状态保留量并定期 prune。"""
    global _CHECKPOINTER
    if _CHECKPOINTER is not None:
        return _CHECKPOINTER
    with _CHECKPOINTER_LOCK:
        if _CHECKPOINTER is None:
            try:
                from langgraph.checkpoint.memory import MemorySaver
                _CHECKPOINTER = MemorySaver()
            except Exception:  # noqa: BLE001
                try:
                    from langgraph.checkpoint.memory import InMemorySaver
                    _CHECKPOINTER = InMemorySaver()
                except Exception as exc:  # noqa: BLE001
                    logger.info("规划 checkpointer 不可用: %s", exc)
                    return None
    return _CHECKPOINTER


def prune_plan_checkpoints(max_threads: int = 200) -> int:
    """按 thread 数上限淘汰旧状态；返回删除的 thread 数。"""
    checkpointer = _CHECKPOINTER
    storage = getattr(checkpointer, "storage", None)
    if not isinstance(storage, dict):
        return 0
    threads: Dict[str, List[Any]] = {}
    for key in list(storage.keys()):
        thread = key[0] if isinstance(key, tuple) and key else str(key)
        threads.setdefault(str(thread), []).append(key)
    overflow = len(threads) - max(1, int(max_threads))
    if overflow <= 0:
        return 0
    removed = 0
    for thread in list(threads.keys())[:overflow]:
        for key in threads[thread]:
            storage.pop(key, None)
        removed += 1
    return removed


__all__ = [
    "PlanGraphDeps", "PlanGraphError", "PlanCancelled", "PlanState",
    "build_plan_graph", "run_plan_graph", "normalize_checklist",
    "fallback_checklist", "checklist_coverage", "planner_prompt_for_tests",
    "get_plan_checkpointer", "prune_plan_checkpoints",
]

# 便于测试与 deep_plan 复用提示词，不额外导出内部函数名
planner_prompt_for_tests = _planner_prompt
