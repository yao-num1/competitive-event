# -*- coding: utf-8 -*-
"""分人群行程基准运行器；默认仅离线自检，真实生成和 Judge 均需显式启用。

用法：
  python server/agent/run_persona_benchmark.py
  python server/agent/run_persona_benchmark.py --answers answers.json --output report.json
  python server/agent/run_persona_benchmark.py --live --rounds 3 --judge --output live-report.json
  python server/agent/run_persona_benchmark.py --ab-live --rounds 3 --judge --output ab-report.json

answers.json 为 {"用例id": "完整答复"}；必须覆盖数据集中的全部用例。
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import random
import re
import sys
import time
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple
from unittest import mock

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

_HERE = os.path.dirname(os.path.abspath(__file__))
_SERVER = os.path.dirname(_HERE)
_ROOT = os.path.dirname(_SERVER)
for _path in (_SERVER, _ROOT):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from agent.evaluation import (  # noqa: E402
    PERSONA_DIMENSIONS, build_persona_report, evaluate_persona_cases, load_persona_cases,
    persona_pairwise_judge, score_persona_answer,
)


def load_answers(path: str, cases: List[Dict[str, Any]]) -> Dict[str, str]:
    """读取完整答案集，防止把缺失答案误算成空答复或完整基准。"""
    with open(path, "r", encoding="utf-8") as f:
        payload = json.load(f)
    if isinstance(payload, dict) and "answers" in payload:
        payload = payload["answers"]
    if not isinstance(payload, dict):
        raise ValueError("answers JSON 必须是 {用例id: 完整答复} 对象")
    expected = {case["id"] for case in cases}
    unknown = set(payload) - expected
    missing = expected - set(payload)
    if unknown or missing:
        raise ValueError(f"答案 ID 不匹配；缺少={sorted(missing)}，未知={sorted(unknown)}")
    answers = {}
    for case_id in sorted(expected):
        answer = payload[case_id]
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError(f"{case_id} 的答案必须是非空字符串")
        answers[case_id] = answer
    return answers


def _ratio(numerator: int, denominator: int):
    return round(numerator / denominator, 3) if denominator else None


def _skeleton_checks(case: Dict[str, Any], skeleton: Dict[str, Any]) -> Dict[str, bool]:
    """使用数据集独立期望值核对真实 API 返回的骨架，而非调用生产归一化函数自证。"""
    request = case["request"]
    expected = case.get("expected_skeleton") or {}
    prefs = (skeleton or {}).get("preferences") or {}
    schedule = (skeleton or {}).get("schedule") or []
    start_date = str(request.get("start_date") or request.get("travel_date") or request.get("date") or "")
    if start_date:
        date_ok = bool(schedule) and prefs.get("start_date") == start_date and schedule[0].get("date") == start_date
    else:
        date_ok = bool(schedule) and all(item.get("date") == "待确认" for item in schedule)
    return {
        "city": prefs.get("destination") == request.get("city"),
        "days": prefs.get("days") == request.get("days"),
        "crowd_type": prefs.get("crowd_type") == expected.get("crowd_type"),
        "num_people": prefs.get("num_people") == expected.get("num_people"),
        "date_consistent": date_ok,
    }


def _run_plan_attempt(client: Any, case: Dict[str, Any], round_index: int,
                      arm: str = "deep") -> Tuple[str, Dict[str, Any]]:
    """执行一次非流式请求并保留技术元数据；空答复也进入统计分母。"""
    payload = dict(case["request"])
    payload["stream"] = False
    started = time.monotonic()
    try:
        response = client.post("/api/plan", json=payload)
        status_code = response.status_code
        body = response.get_json(silent=True) or {}
        if not isinstance(body, dict):
            body = {"error": "响应不是 JSON 对象"}
    except Exception as exc:  # noqa: BLE001 — 记录本例后继续完整基准
        status_code = 0
        body = {"error": str(exc)}
    answer = str(body.get("reply") or "")
    skeleton = body.get("plan_skeleton") or {}
    candidate_pois = skeleton.get("candidate_pois") or {}
    skeleton_sha256 = hashlib.sha256(json.dumps(
        skeleton, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    technical_succeeded = bool(
        status_code == 200 and body.get("success", True) is not False and answer.strip())
    scenario = " ".join(str(payload.get(key) or "")
                        for key in ("special_needs", "scenario", "revision_request"))
    attempt = {
        "round": round_index,
        "case_id": case["id"],
        "arm": arm,
        "http_status": status_code,
        "technical_succeeded": technical_succeeded,
        "response_elapsed_ms": round((time.monotonic() - started) * 1000),
        "route_mode": body.get("route_mode"),
        "deep_attempted": bool(body.get("deep_attempted")),
        "deep_succeeded": body.get("deep_succeeded") is True,
        "fallback_reason": body.get("fallback_reason"),
        "deep_meta": body.get("deep_meta") or {},
        "data_source_status": body.get("data_source_status") or {},
        "data_elapsed_ms": body.get("data_elapsed_ms"),
        "candidate_pois": candidate_pois,
        "plan_skeleton_sha256": skeleton_sha256,
        "executability": body.get("executability") or {},
        "repair_attempts": body.get("repair_attempts", 0),
        "skeleton_checks": _skeleton_checks(case, skeleton),
        "scenario_weather_conflict": bool(
            "高温" in scenario and re.search(r"雨夹雪|小雪|大雪|降雪|寒潮", answer)),
        "answer_chars": len(answer),
        "error": None if technical_succeeded else (body.get("error") or body.get("clarification") or "空答复"),
    }
    print(f"[live:{arm}] {case['id']}: technical={technical_succeeded}, "
          f"deep={attempt['deep_succeeded']}, fallback={attempt['fallback_reason']}", flush=True)
    return answer, attempt


def generate_live_round(cases: List[Dict[str, Any]], app_module: Any,
                        round_index: int) -> Tuple[Dict[str, str], List[Dict[str, Any]]]:
    """执行一轮真实 /api/plan；技术失败也保留记录，避免中断后丢失成功率分母。"""
    client = app_module.app.test_client()
    answers = {}
    attempts = []
    for case in cases:
        print(f"[live] 第 {round_index} 轮：{case['id']}（{case['cohort']}）...", flush=True)
        answer, attempt = _run_plan_attempt(client, case, round_index)
        answers[case["id"]] = answer
        attempts.append(attempt)
    return answers, attempts


def _capture_plan_data_snapshot(app_module: Any, request: Dict[str, Any]) -> Dict[str, Any]:
    """每对样本只获取一次外部数据，之后向两条链路重放相同快照。"""
    data = copy.deepcopy(request)
    try:
        data["plan_skeleton"] = app_module.build_plan_skeleton(data)
    except Exception as exc:  # noqa: BLE001 — 与生产接口使用同一骨架降级
        data["plan_skeleton"] = app_module.build_plan_fallback(str(exc), data)
    text = app_module._fetch_plan_real_data(data)
    skeleton = copy.deepcopy(data.get("plan_skeleton") or {})
    snapshot = {
        "real_data_text": str(text or ""),
        "data_source_status": copy.deepcopy(data.get("real_data_sources") or {}),
        "data_elapsed_ms": data.get("real_data_elapsed_ms"),
        "candidate_pois": copy.deepcopy(data.get("candidate_pois") or {}),
        "plan_skeleton": skeleton,
        "plan_skeleton_sha256": hashlib.sha256(json.dumps(
            skeleton, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest(),
    }
    encoded = json.dumps(snapshot, ensure_ascii=False, sort_keys=True).encode("utf-8")
    snapshot["sha256"] = hashlib.sha256(encoded).hexdigest()
    return snapshot


def _generate_ab_arm(client: Any, app_module: Any, case: Dict[str, Any],
                     round_index: int, arm: str,
                     snapshot: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """仅在基准进程内强制路由，并计量生成调用；不改变生产路由规则。"""
    original_deep = app_module._get_deep_plan()
    if original_deep is None:
        raise RuntimeError("深度规划模块不可用，无法执行配对 A/B")
    routed_deep = SimpleNamespace(
        should_use_deep_plan=lambda data: arm == "experiment",
        generate_deep_plan=original_deep.generate_deep_plan,
    )

    def replay_snapshot(data):
        data["real_data_sources"] = copy.deepcopy(snapshot["data_source_status"])
        data["real_data_elapsed_ms"] = snapshot["data_elapsed_ms"]
        data["candidate_pois"] = copy.deepcopy(snapshot["candidate_pois"])
        data["plan_skeleton"] = copy.deepcopy(snapshot["plan_skeleton"])
        return snapshot["real_data_text"]

    original_llm = app_module.call_llm
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    usage_seen = False
    calls = 0

    def metered_llm(*args, **kwargs):
        nonlocal calls, usage_seen
        calls += 1
        result = original_llm(*args, **kwargs)
        result_usage = result.get("usage") if isinstance(result, dict) else None
        if isinstance(result_usage, dict):
            usage_seen = True
            for name in usage:
                value = result_usage.get(name)
                if isinstance(value, (int, float)):
                    usage[name] += int(value)
        return result

    with mock.patch.object(app_module, "_fetch_plan_real_data", new=replay_snapshot), \
            mock.patch.object(app_module, "_get_deep_plan", new=lambda: routed_deep), \
            mock.patch.object(app_module, "call_llm", new=metered_llm), \
            mock.patch.object(app_module, "_get_llm_cache", new=lambda: None, create=True):
        answer, attempt = _run_plan_attempt(client, case, round_index, arm=arm)
    attempt["llm_calls"] = calls
    attempt["token_usage"] = usage if usage_seen else None
    attempt["shared_data_sha256"] = snapshot["sha256"]
    return answer, attempt


def generate_live_ab_round(cases: List[Dict[str, Any]], app_module: Any,
                           round_index: int, rng: random.Random) -> List[Dict[str, Any]]:
    """生成同题同数据的 Legacy/深度配对答案，并平衡执行及盲评位置顺序。"""
    client = app_module.app.test_client()
    pairs = []
    for case in cases:
        print(f"[live-ab] 第 {round_index} 轮：{case['id']}（{case['cohort']}）...", flush=True)
        snapshot = _capture_plan_data_snapshot(app_module, case["request"])
        order = ["control", "experiment"]
        rng.shuffle(order)
        pair = {
            "round": round_index, "case_id": case["id"], "generation_order": order,
            "judge_swap": rng.random() < 0.5, "shared_data": snapshot,
        }
        for arm in order:
            answer, attempt = _generate_ab_arm(
                client, app_module, case, round_index, arm, snapshot)
            pair[arm] = {"answer": answer, "generation": attempt}
        control = pair["control"]["generation"]
        experiment = pair["experiment"]["generation"]
        same_candidates = all(
            arm.get("candidate_pois") == snapshot["candidate_pois"] for arm in (control, experiment))
        same_skeleton = all(
            arm.get("plan_skeleton_sha256") == snapshot["plan_skeleton_sha256"]
            for arm in (control, experiment))
        pair["fair_pair"] = bool(
            control["route_mode"] == "legacy" and not control["deep_attempted"]
            and experiment["route_mode"] == "deep" and experiment["deep_attempted"]
            and control["shared_data_sha256"] == experiment["shared_data_sha256"]
            and control["data_source_status"] == experiment["data_source_status"]
            and same_candidates and same_skeleton
        )
        pair["fairness"] = {
            "same_request": True, "same_data_snapshot": control["data_source_status"] == experiment["data_source_status"],
            "same_candidate_pois": same_candidates,
            "same_plan_skeleton": same_skeleton,
            "control_forced_legacy": control["route_mode"] == "legacy" and not control["deep_attempted"],
            "experiment_forced_deep": experiment["route_mode"] == "deep" and experiment["deep_attempted"],
            "llm_response_cache_disabled": True,
        }
        pairs.append(pair)
    return pairs


def summarize_generation(attempts: List[Dict[str, Any]]) -> Dict[str, Any]:
    """分层汇总技术完成、内部审校、深度发布、数据状态和确定性骨架检查。"""
    total = len(attempts)
    technical = sum(1 for item in attempts if item.get("technical_succeeded"))
    deep_attempted = sum(1 for item in attempts if item.get("deep_attempted"))
    deep_succeeded = sum(1 for item in attempts if item.get("deep_succeeded"))
    critic_checked = 0
    critic_valid = 0
    critic_passed = 0
    fallback_reasons = {}
    source_statuses = {}
    data_latencies = []
    for item in attempts:
        meta = item.get("deep_meta") or {}
        parse_error = bool(meta.get("parse_error"))
        try:
            critic_attempts = int(meta.get("critic_attempts") or 0)
        except (TypeError, ValueError):
            critic_attempts = 0
        if parse_error or critic_attempts > 0:
            critic_checked += 1
            if not parse_error and meta.get("failure_reason") != "critic_output_invalid":
                critic_valid += 1
        if meta.get("passed") is True:
            critic_passed += 1
        reason = item.get("fallback_reason")
        if reason:
            fallback_reasons[reason] = fallback_reasons.get(reason, 0) + 1
        for status in (item.get("data_source_status") or {}).values():
            value = str(status.get("status") or "unknown")
            source_statuses[value] = source_statuses.get(value, 0) + 1
        latency = item.get("data_elapsed_ms")
        if isinstance(latency, (int, float)) and latency >= 0:
            data_latencies.append(float(latency))
    skeleton_fields = ("city", "days", "crowd_type", "num_people", "date_consistent")
    skeleton_rates = {
        field: _ratio(sum(1 for item in attempts if (item.get("skeleton_checks") or {}).get(field) is True), total)
        for field in skeleton_fields
    }
    return {
        "requests": total,
        "technical_succeeded": technical,
        "technical_success_rate": _ratio(technical, total),
        "deep_attempted": deep_attempted,
        "deep_succeeded": deep_succeeded,
        "deep_publish_rate": _ratio(deep_succeeded, deep_attempted),
        "critic_structural_checked": critic_checked,
        "critic_structural_valid": critic_valid,
        "critic_structural_valid_rate": _ratio(critic_valid, critic_checked),
        "critic_passed": critic_passed,
        "critic_pass_rate": _ratio(critic_passed, critic_checked),
        "legacy_fallback": sum(1 for item in attempts
                               if item.get("fallback_reason") not in (None, "", "guardrail_blocked")),
        "guardrail_blocked": sum(1 for item in attempts if item.get("fallback_reason") == "guardrail_blocked"),
        "fallback_reasons": fallback_reasons,
        "skeleton_field_correct_rate": skeleton_rates,
        "skeleton_all_correct_rate": _ratio(sum(
            1 for item in attempts
            if all((item.get("skeleton_checks") or {}).get(field) is True for field in skeleton_fields)), total),
        "scenario_weather_conflicts": sum(1 for item in attempts if item.get("scenario_weather_conflict")),
        "data_source_status_counts": source_statuses,
        "data_elapsed_p95_ms": (round(sorted(data_latencies)[math.ceil(len(data_latencies) * 0.95) - 1])
                                if data_latencies else None),
    }


def _bootstrap_mean_ci(values: List[float], seed: Any) -> List[Any]:
    """对配对差值做确定性 Bootstrap；少于两对时不伪装出置信区间。"""
    if len(values) < 2:
        return [None, None]
    rng = random.Random(str(seed))
    means = []
    for _ in range(2000):
        sample = [values[rng.randrange(len(values))] for _ in values]
        means.append(sum(sample) / len(sample))
    means.sort()
    return [
        round(means[math.ceil(len(means) * 0.025) - 1], 3),
        round(means[math.ceil(len(means) * 0.975) - 1], 3),
    ]


def _paired_score_summary(entries: List[Tuple[float, float]], seed: Any) -> Dict[str, Any]:
    deltas = [experiment - control for control, experiment in entries]
    return {
        "samples": len(entries),
        "control_mean": round(sum(control for control, _ in entries) / len(entries), 3) if entries else None,
        "experiment_mean": round(sum(experiment for _, experiment in entries) / len(entries), 3) if entries else None,
        "delta": round(sum(deltas) / len(deltas), 3) if deltas else None,
        "delta_ci95": _bootstrap_mean_ci(deltas, seed),
    }


def _operational_summary(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    generations = [result["generation"] for result in results]
    latencies = sorted(float(item["response_elapsed_ms"]) for item in generations
                       if isinstance(item.get("response_elapsed_ms"), (int, float)))
    usage_rows = [item["token_usage"] for item in generations if isinstance(item.get("token_usage"), dict)]
    return {
        "requests": len(generations),
        "technical_success_rate": _ratio(
            sum(1 for item in generations if item.get("technical_succeeded")), len(generations)),
        "response_p50_ms": (round(latencies[math.ceil(len(latencies) * 0.50) - 1]) if latencies else None),
        "response_p95_ms": (round(latencies[math.ceil(len(latencies) * 0.95) - 1]) if latencies else None),
        "latency_scope": "excludes_shared_data_prefetch",
        "llm_calls_total": sum(int(item.get("llm_calls") or 0) for item in generations),
        "token_usage_total": ({name: sum(int(row.get(name) or 0) for row in usage_rows)
                               for name in ("prompt_tokens", "completion_tokens", "total_tokens")}
                              if usage_rows else None),
    }


def build_paired_ab_summary(pairs: List[Dict[str, Any]], control_results: List[Dict[str, Any]],
                            experiment_results: List[Dict[str, Any]], seed: int) -> Dict[str, Any]:
    """按 case_id+round 对齐两臂；只有公平配对进入效果差值，失败答复仍保留。"""
    def index_results(results):
        indexed = {}
        for result in results:
            key = (result["case_id"], result["round"])
            if key in indexed:
                raise ValueError(f"重复配对结果: {key}")
            indexed[key] = result
        return indexed

    control_by_key = index_results(control_results)
    experiment_by_key = index_results(experiment_results)
    expected = {(pair["case_id"], pair["round"]) for pair in pairs}
    if len(expected) != len(pairs) or set(control_by_key) != expected or set(experiment_by_key) != expected:
        raise ValueError("A/B 结果的 case_id+round 未完整一一配对")
    fair_pairs = [pair for pair in pairs if pair.get("fair_pair")]
    fair_keys = {(pair["case_id"], pair["round"]) for pair in fair_pairs}
    fair_control = [control_by_key[key] for key in sorted(fair_keys)]
    fair_experiment = [experiment_by_key[key] for key in sorted(fair_keys)]

    complete = []
    for control, experiment in zip(fair_control, fair_experiment):
        control_scores = control["critic"].get("scores") or {}
        experiment_scores = experiment["critic"].get("scores") or {}
        if (control["critic"].get("status") == "completed"
                and experiment["critic"].get("status") == "completed"
                and all(name in control_scores and name in experiment_scores for name in PERSONA_DIMENSIONS)):
            complete.append((control_scores, experiment_scores))
    dimensions = {}
    for dimension in PERSONA_DIMENSIONS:
        entries = [(control[dimension], experiment[dimension]) for control, experiment in complete]
        dimensions[dimension] = _paired_score_summary(entries, f"{seed}:{dimension}")
    overall_entries = [(
        sum(control[name] for name in PERSONA_DIMENSIONS) / len(PERSONA_DIMENSIONS),
        sum(experiment[name] for name in PERSONA_DIMENSIONS) / len(PERSONA_DIMENSIONS),
    ) for control, experiment in complete]
    overall = _paired_score_summary(overall_entries, f"{seed}:overall")

    preference_counts = {"control_win": 0, "experiment_win": 0, "tie": 0}
    for pair in fair_pairs:
        judgement = pair.get("pairwise_judge") or {}
        if judgement.get("status") == "completed" and judgement.get("winner") in ("control", "experiment", "tie"):
            preference_counts[f"{judgement['winner']}_win" if judgement["winner"] != "tie" else "tie"] += 1
    preference_total = sum(preference_counts.values())
    preferences = {
        **preference_counts,
        "completed": preference_total,
        "control_win_rate": _ratio(preference_counts["control_win"], preference_total),
        "experiment_win_rate": _ratio(preference_counts["experiment_win"], preference_total),
        "tie_rate": _ratio(preference_counts["tie"], preference_total),
    }

    gate_counts = {}
    for arm, results in (("control", fair_control), ("experiment", fair_experiment)):
        gate_counts[arm] = {status: sum(1 for result in results if result["hard_gate"]["status"] == status)
                            for status in ("pass", "fail", "unknown")}
    total_fair = len(fair_pairs)
    control_pass_rate = _ratio(gate_counts["control"]["pass"], total_fair)
    experiment_pass_rate = _ratio(gate_counts["experiment"]["pass"], total_fair)
    pass_delta = (round(experiment_pass_rate - control_pass_rate, 3)
                  if control_pass_rate is not None and experiment_pass_rate is not None else None)
    hard_gate = {
        **gate_counts,
        "verified_pass_rate": {"control": control_pass_rate, "experiment": experiment_pass_rate},
        "verified_pass_rate_delta": pass_delta,
        "note": "unknown 未由人工核验，不等于通过或违规",
    }
    ci_low, ci_high = overall["delta_ci95"]
    advantage_supported = bool(
        ci_low is not None and ci_low > 0 and pass_delta is not None and pass_delta >= 0
        and preference_total and preference_counts["experiment_win"] > preference_counts["control_win"])
    control_advantage = bool(
        ci_high is not None and ci_high < 0 and pass_delta is not None and pass_delta <= 0
        and preference_total and preference_counts["control_win"] > preference_counts["experiment_win"])
    return {
        "pairs": len(pairs),
        "valid_pairs": total_fair,
        "excluded_unfair_pairs": [{"case_id": pair["case_id"], "round": pair["round"]}
                                  for pair in pairs if not pair.get("fair_pair")],
        "judge_overall": overall,
        "judge_dimensions": dimensions,
        "pairwise_preferences": preferences,
        "hard_gate": hard_gate,
        "operational": {
            "control": _operational_summary(fair_control),
            "experiment": _operational_summary(fair_experiment),
        },
        "multi_agent_advantage_supported": advantage_supported,
        "control_advantage_supported": control_advantage,
        "conclusion": ("multi_agent_better" if advantage_supported else
                       ("control_better" if control_advantage else "not_proven")),
        "human_samples": 0,
        "user_feedback_samples": 0,
        "semantic_quality_verified": False,
    }


def run_live_ab_benchmark(cases: List[Dict[str, Any]], app_module: Any, rounds: int,
                          judge_fn: Any, seed: int) -> Dict[str, Any]:
    """真实配对生成与独立评估；所有生成和评审结果均随报告保存。"""
    rng = random.Random(seed)
    pairs = []
    for round_index in range(1, rounds + 1):
        pairs.extend(generate_live_ab_round(cases, app_module, round_index, rng))
    by_case = {case["id"]: case for case in cases}
    control_results = []
    experiment_results = []
    for pair in pairs:
        case = by_case[pair["case_id"]]
        control_result = score_persona_answer(
            case, pair["control"]["answer"], evaluation_mode="live_ab_control", judge_fn=judge_fn)
        experiment_result = score_persona_answer(
            case, pair["experiment"]["answer"], evaluation_mode="live_ab_experiment", judge_fn=judge_fn)
        control_result.update(round=pair["round"], generation=pair["control"]["generation"], arm="control")
        experiment_result.update(round=pair["round"], generation=pair["experiment"]["generation"], arm="experiment")
        pair["pairwise_judge"] = (persona_pairwise_judge(
            case, pair["control"]["answer"], pair["experiment"]["answer"], judge_fn,
            swap=pair["judge_swap"]) if judge_fn else {"status": "not_run", "scores": {}})
        control_results.append(control_result)
        experiment_results.append(experiment_result)
    control_report = build_persona_report(control_results, "live_ab_control")
    experiment_report = build_persona_report(experiment_results, "live_ab_experiment")
    control_report["generation_summary"] = summarize_generation(
        [result["generation"] for result in control_results])
    experiment_report["generation_summary"] = summarize_generation(
        [result["generation"] for result in experiment_results])
    summary = build_paired_ab_summary(pairs, control_results, experiment_results, seed)
    summary.update(rounds=rounds, cases_per_round=len(cases), random_seed=seed)
    return {
        "schema_version": "smarttourism.persona-plan-ab-benchmark.v1",
        "evaluation_mode": "live_pairwise_ab",
        "summary": summary,
        "control": control_report,
        "experiment": experiment_report,
        "pairs": pairs,
        "fairness_config": {
            "provider": app_module.API_CONFIG.get("provider"),
            "model": app_module.API_CONFIG.get("model"),
            "default_temperature": app_module.API_CONFIG.get("temperature"),
            "shared_data_snapshot_per_pair": True,
            "llm_response_cache_disabled_for_generation": True,
            "pairwise_answer_order_balanced_by_seed": True,
        },
        "limitations": [
            "独立 Judge 不是人工可执行性核验，也不是真实用户满意度",
            "Bootstrap 置信区间依赖当前样本，小样本结论需扩大复验",
            "两臂响应耗时排除了共同的数据预抓取，预抓取耗时单独保存在 shared_data",
        ],
    }


def save_report(report: Dict[str, Any], path: str) -> None:
    absolute = os.path.abspath(path)
    os.makedirs(os.path.dirname(absolute), exist_ok=True)
    with open(absolute, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="分人群行程生成质量基准")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--answers", help="已保存答案 JSON：{用例id: 完整答复}")
    source.add_argument("--live", action="store_true", help="调用真实 /api/plan，可能产生 API 费用")
    source.add_argument("--ab-live", action="store_true",
                        help="同数据配对生成 Legacy/多 Agent 答案，调用量和费用约为单链路两倍")
    parser.add_argument("--judge", action="store_true", help="额外调用独立 LLM 六维评审，可能产生 API 费用")
    parser.add_argument("--rounds", type=int, default=1, help="真实生成重复轮数；每轮均运行全部用例")
    parser.add_argument("--seed", type=int, default=20261125, help="A/B 执行顺序、盲评位置和 Bootstrap 随机种子")
    parser.add_argument("--output", help="将完整分层报告保存为 JSON")
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.judge and not (args.live or args.ab_live or args.answers):
        parser.error("--judge 必须与 --live、--ab-live 或 --answers 一起使用")
    if not 1 <= args.rounds <= 10:
        parser.error("--rounds 必须在 1-10 之间")
    if args.answers and args.rounds != 1:
        parser.error("--answers 是固定答案复评，不支持 --rounds")
    try:
        cases = load_persona_cases()
        if not (args.live or args.ab_live or args.answers):
            # 空答案应触发确定性失败；只验证评分器可执行，不产生质量结论。
            probe = score_persona_answer(cases[0], "", evaluation_mode="self_check")
            if probe["hard_gate"]["status"] != "fail" or probe["semantic_quality_verified"]:
                raise RuntimeError("评分器自检未得到预期结果")
            print(f"自检通过：{len(cases)} 条用例，{len(probe['rule_scores']['dimensions'])} 个评分维度。")
            for case in cases:
                print(f"  - {case['id']}: {case['cohort']} / {'、'.join(case['scenarios'])}")
            print("未调用真实模型，未生成内容质量分；Mock/规则结果均不代表真实用户满意度。")
            return 0

        app_module = None
        evaluation_mode = "saved_answers"
        if args.ab_live:
            import app as app_module  # type: ignore  # noqa: PLC0415
            judge_fn = app_module.call_llm if args.judge else None
            report = run_live_ab_benchmark(cases, app_module, args.rounds, judge_fn, args.seed)
        elif args.live:
            import app as app_module  # type: ignore  # noqa: PLC0415
            evaluation_mode = "live_model"
            judge_fn = app_module.call_llm if args.judge else None
            all_results = []
            all_attempts = []
            all_answers = {}
            for round_index in range(1, args.rounds + 1):
                answers, attempts = generate_live_round(cases, app_module, round_index)
                all_answers[str(round_index)] = answers
                all_attempts.extend(attempts)
                round_report = evaluate_persona_cases(
                    cases, answers, judge_fn=judge_fn, evaluation_mode=evaluation_mode)
                by_case = {item["case_id"]: item for item in attempts}
                for result in round_report["cases"]:
                    result["round"] = round_index
                    result["generation"] = by_case[result["case_id"]]
                    all_results.append(result)
            report = build_persona_report(all_results, evaluation_mode)
            report["summary"]["rounds"] = args.rounds
            report["summary"]["cases_per_round"] = len(cases)
            report["generation_summary"] = summarize_generation(all_attempts)
            report["answers"] = all_answers
        else:
            answers = load_answers(args.answers, cases)
            judge_fn = None
            if args.judge:
                import app as app_module  # type: ignore  # noqa: PLC0415
                judge_fn = app_module.call_llm
            report = evaluate_persona_cases(
                cases, answers, judge_fn=judge_fn, evaluation_mode=evaluation_mode)
        if args.output:
            save_report(report, args.output)
            print(f"完整报告已保存: {os.path.abspath(args.output)}")
        print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
        if "generation_summary" in report:
            print(json.dumps(report["generation_summary"], ensure_ascii=False, indent=2))
        if args.ab_live:
            print(json.dumps({
                "control_generation": report["control"]["generation_summary"],
                "experiment_generation": report["experiment"]["generation_summary"],
            }, ensure_ascii=False, indent=2))
        print("注意：规则分是代理指标；unknown 未核验；独立 Judge、人工与用户反馈不可互相替代。")
        if args.ab_live:
            return 1 if not report["summary"]["valid_pairs"] else 0
        return 1 if report["summary"]["hard_gate"]["fail"] else 0
    except (OSError, ValueError, RuntimeError, KeyError, json.JSONDecodeError) as exc:
        print(f"运行失败: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
