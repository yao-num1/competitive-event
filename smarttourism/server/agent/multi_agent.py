# -*- coding: utf-8 -*-
"""
SmartTourism · Multi-Agent 多智能体协作层
==========================================
在 LangGraph 上实现 supervisor（规划-执行-审校）多智能体模式：

    START → planner → executor → critic ──(pass)──→ finalize → END
                          ▲          │
                          └─(revise)─┘   审校不通过则带反馈回炉重做（最多 max_revisions 次）

三个角色各司其职（都用同一个 call_llm_fn，靠不同 system 提示词区分）：
  planner   规划 Agent：把用户需求拆成结构化执行计划（要点/需查数据/输出结构）
  executor  执行 Agent：按计划产出草稿，可调用工具获取实时数据（复用 tools.run_function_calling）
  critic    审校 Agent：对照评审标准检查草稿（是否答到点上/是否基于工具真实数据/有无幻觉/是否完整），
                       返回严格 JSON {pass, feedback}；不通过则把 feedback 交回 executor 重写

价值：相比单 Agent 一次生成，加入独立「审校」角色可显著降低幻觉与漏答，是生产级 Agent 的常见范式。
"""

from __future__ import annotations

import json
import logging
import operator
import re
import time
from typing import Annotated, Any, Callable, Dict, List, Optional, TypedDict

from langgraph.graph import StateGraph, START, END
from pydantic import BaseModel, ConfigDict, Field

from agent.structured_output import generate_structured
from agent.tools import ToolRegistry, run_function_calling

logger = logging.getLogger("agent.multi_agent")


# ==================== 状态 ====================

class MultiAgentState(TypedDict, total=False):
    input: str
    plan: str
    draft: str
    critique: Dict[str, Any]
    constraint_errors: List[str]
    execution_report: Dict[str, Any]
    revisions: int
    reply: str
    trace: Annotated[List[Dict[str, Any]], operator.add]
    meta: Dict[str, Any]


# ==================== 角色提示词（含 ROLE 标记，便于测试与追踪） ====================

_PLANNER_PROMPT = """[ROLE:planner]
你是文旅多智能体系统中的「规划 Agent」。把用户需求拆解成简洁的执行计划，供执行 Agent 使用。
只输出计划本身，不要寒暄。计划包含：
1. 需要产出的内容类型与结构（如：行程/文案/推荐清单）
2. 需要调用哪些工具获取实时数据（天气/POI/知识库/费用等）
3. 必须覆盖的要点与约束（目的地/天数/预算/人群等）
控制在 200 字以内。"""

_EXECUTOR_PROMPT = """[ROLE:executor]
你是文旅多智能体系统中的「执行 Agent」。严格按照规划 Agent 的计划产出最终内容。
要求：
- 若可用工具，请先调用工具获取真实数据，再基于返回数据作答，严禁编造价格/时间/地址；
- 输出结构清晰（善用小标题、列表、表格）；
- 若收到审校 Agent 的修改意见，必须针对性修正后再输出完整新版本。"""

_CRITIC_PROMPT = """[ROLE:critic]
你是文旅多智能体系统中的「审校 Agent」。对照下列标准检查执行 Agent 的草稿：
1. 相关性：是否直接回答了用户需求；
2. 事实性：价格/时间/地址等是否标注来源、是否存在编造嫌疑；
3. 完整性：计划要求的要点是否都覆盖；
4. 合规性：有无违规/极限词/虚假承诺。

只输出结构化审校结果：
{"pass": true 或 false, "failed_checks": ["未通过规则的简短代码"], "feedback": "具体、可执行的修改意见；通过则留空"}"""


# ==================== 工具函数 ====================

class CritiqueResult(BaseModel):
    """审校 Agent 的结构化输出；pass 通过别名避开 Python 关键字。"""

    model_config = ConfigDict(populate_by_name=True)

    passed: bool = Field(..., alias="pass")
    failed_checks: List[str] = Field(default_factory=list)
    feedback: str = ""


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    """从模型输出中稳健地抽取第一个 JSON 对象。"""
    if not text:
        return None
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        pass
    m = re.search(r"\{[\s\S]*\}", text)
    if m:
        try:
            return json.loads(m.group())
        except json.JSONDecodeError:
            return None
    return None


def _content_of(resp: Any) -> str:
    """从 call_llm 返回中取文本内容；出错则返回错误说明。"""
    if not isinstance(resp, dict):
        return ""
    if "error" in resp:
        return f"（上游模型调用失败：{resp['error']}）"
    try:
        return resp["choices"][0]["message"].get("content", "") or ""
    except (KeyError, IndexError, TypeError):
        return ""


# ==================== 图构造 ====================

def create_multi_agent_graph(
    call_llm_fn: Callable[..., Dict[str, Any]],
    tool_registry: Optional[Any] = None,
    max_revisions: int = 2,
    max_tool_iters: int = 5,
    checkpointer: Any = None,
    planner_prompt: str = _PLANNER_PROMPT,
    executor_prompt: str = _EXECUTOR_PROMPT,
    critic_prompt: str = _CRITIC_PROMPT,
    draft_fn: Optional[Callable[[MultiAgentState], Dict[str, Any]]] = None,
):
    """构造并编译「规划-执行-审校」多智能体图。

    Args:
        call_llm_fn:    LLM 调用函数（签名同 app.call_llm，支持 tools/tool_choice/skill_name）
        tool_registry:  执行 Agent 可用的工具注册中心（可为 None → 执行 Agent 不用工具）
        max_revisions:  审校不通过时最多回炉次数
        max_tool_iters: 执行 Agent 内部 function-calling 最大轮数
        checkpointer:   可选 LangGraph checkpointer
        draft_fn:       可选执行器，接收图状态并返回 {content, tool_calls}；不传则沿用原工具调用链路
    """
    registry = tool_registry if tool_registry is not None else ToolRegistry()

    def planner_node(state: MultiAgentState) -> Dict[str, Any]:
        started = time.monotonic()
        user_input = state.get("input", "")
        resp = call_llm_fn(
            [{"role": "system", "content": planner_prompt},
             {"role": "user", "content": user_input}],
            skill_name="plan",
        )
        plan = _content_of(resp).strip() or "（规划失败，按通用方式直接产出）"
        return {"plan": plan, "revisions": 0,
                "trace": [{"node": "planner", "plan_preview": plan[:120],
                           "latency_ms": round((time.monotonic() - started) * 1000)}]}

    def executor_node(state: MultiAgentState) -> Dict[str, Any]:
        started = time.monotonic()
        if draft_fn is not None:
            # 深度规划等场景可复用同一张图，但改用结构化输出执行器。
            result = draft_fn(state)
        else:
            user_input = state.get("input", "")
            plan = state.get("plan", "")
            # 第二轮起带上审校意见，要求针对性修正
            prev_critique = state.get("critique") or {}
            feedback = prev_critique.get("feedback", "") if not prev_critique.get("pass", True) else ""

            sys_parts = [executor_prompt, f"\n\n## 规划 Agent 的计划\n{plan}"]
            if feedback:
                sys_parts.append(f"\n\n## 审校 Agent 的修改意见（必须逐条修正）\n{feedback}")

            messages = [
                {"role": "system", "content": "\n".join(sys_parts)},
                {"role": "user", "content": user_input},
            ]
            result = run_function_calling(
                messages, call_llm_fn, registry,
                max_iters=max_tool_iters, skill_name="",
            )
        if not isinstance(result, dict):
            raise TypeError("draft_fn 必须返回 dict，且至少包含 content 字段")
        draft = result.get("content") or result.get("error") or "（执行失败）"
        # 首次执行 revisions=0；已有草稿说明是回炉重写 → +1
        revisions = state.get("revisions", 0) + (1 if state.get("draft") else 0)
        return {
            "draft": draft,
            "constraint_errors": list(result.get("constraint_errors") or []),
            "execution_report": dict(result.get("execution_report") or {}),
            "revisions": revisions,
            "trace": [{"node": "executor", "revision": revisions,
                       "tool_calls": result.get("tool_calls", 0),
                       "constraint_errors": list(result.get("constraint_errors") or []),
                       "latency_ms": round((time.monotonic() - started) * 1000)}],
        }

    def critic_node(state: MultiAgentState) -> Dict[str, Any]:
        started = time.monotonic()
        draft = state.get("draft", "")
        user_input = state.get("input", "")
        constraint_errors = list(state.get("constraint_errors") or [])
        if constraint_errors:
            critique = {
                "pass": False,
                "failed_checks": constraint_errors,
                "feedback": "请先修正确定性约束错误：" + "；".join(constraint_errors),
                "attempts": 0,
            }
        else:
            result = generate_structured(
                CritiqueResult,
                call_llm_fn,
                f"用户需求：{user_input}\n\n执行 Agent 草稿：\n{draft}",
                mode="tool",
                extra_instruction=critic_prompt,
                max_repair=1,
                tool_name="submit_critique",
            )
            data = result.get("data")
            if data is None:
                logger.warning("审校结构化输出失败: %s", result.get("errors"))
                critique = {
                    "pass": False,
                    "failed_checks": ["critic_output_invalid"],
                    "feedback": "审校 Agent 未返回合法结构化结果",
                    "parse_error": True,
                    "attempts": result.get("attempts", 0),
                    "errors": list(result.get("errors") or []),
                }
            else:
                critique = {
                    "pass": data.passed,
                    "failed_checks": [str(item)[:80] for item in data.failed_checks if str(item).strip()],
                    "feedback": data.feedback.strip(),
                    "attempts": result.get("attempts", 1),
                }
        return {"critique": critique,
                "trace": [{"node": "critic", "pass": critique["pass"],
                           "failed_checks": critique.get("failed_checks", []),
                           "parse_error": bool(critique.get("parse_error")),
                           "attempts": critique.get("attempts", 0),
                           "feedback_preview": critique["feedback"][:120],
                           "latency_ms": round((time.monotonic() - started) * 1000)}]}

    def route_after_critic(state: MultiAgentState) -> str:
        critique = state.get("critique") or {}
        if critique.get("pass", False) or critique.get("parse_error"):
            return "finalize"
        if state.get("revisions", 0) >= max_revisions:
            return "finalize"  # 达到回炉上限，强制收尾（避免无限循环）
        return "executor"

    def finalize_node(state: MultiAgentState) -> Dict[str, Any]:
        critique = state.get("critique") or {}
        reply = state.get("draft", "") or "抱歉，未能生成内容。"
        forced = (not critique.get("pass", False)) and not critique.get("parse_error") \
            and state.get("revisions", 0) >= max_revisions
        if critique.get("parse_error"):
            failure_reason = "critic_output_invalid"
        elif forced:
            failure_reason = "critic_rejected"
        elif not reply.strip():
            failure_reason = "empty_plan"
        else:
            failure_reason = ""
        return {
            "reply": reply,
            "meta": {
                "revisions": state.get("revisions", 0),
                "passed": bool(critique.get("pass", False)),
                "forced_finalize": forced,
                "failure_reason": failure_reason,
                "failed_checks": list(critique.get("failed_checks") or []),
                "critic_attempts": critique.get("attempts", 0),
                "last_feedback": critique.get("feedback", ""),
                "parse_error": bool(critique.get("parse_error", False)),
                "execution_report": dict(state.get("execution_report") or {}),
            },
            "trace": [{"node": "finalize", "revisions": state.get("revisions", 0),
                       "passed": bool(critique.get("pass", False)), "forced": forced,
                       "failure_reason": failure_reason}],
        }

    builder = StateGraph(MultiAgentState)
    builder.add_node("planner", planner_node)
    builder.add_node("executor", executor_node)
    builder.add_node("critic", critic_node)
    builder.add_node("finalize", finalize_node)

    builder.add_edge(START, "planner")
    builder.add_edge("planner", "executor")
    builder.add_edge("executor", "critic")
    builder.add_conditional_edges("critic", route_after_critic,
                                  {"executor": "executor", "finalize": "finalize"})
    builder.add_edge("finalize", END)

    return builder.compile(checkpointer=checkpointer)


def run_multi_agent(
    graph: Any,
    user_input: str,
    thread_id: Optional[str] = None,
) -> Dict[str, Any]:
    """运行多智能体图，返回 {reply, revisions, passed, trace}。"""
    init: Dict[str, Any] = {"input": user_input, "trace": [], "revisions": 0}
    config = {"configurable": {"thread_id": thread_id}} if thread_id else None
    final = graph.invoke(init, config=config) if config else graph.invoke(init)
    meta = final.get("meta", {})
    return {
        "reply": final.get("reply", ""),
        "revisions": meta.get("revisions", final.get("revisions", 0)),
        "passed": meta.get("passed", True),
        "forced_finalize": meta.get("forced_finalize", False),
        "failure_reason": meta.get("failure_reason", ""),
        "failed_checks": meta.get("failed_checks", []),
        "critic_attempts": meta.get("critic_attempts", 0),
        "last_feedback": meta.get("last_feedback", ""),
        "parse_error": meta.get("parse_error", False),
        "execution_report": meta.get("execution_report", {}),
        "trace": final.get("trace", []),
    }
