# -*- coding: utf-8 -*-
"""分人群基准的离线单元测试；不访问网络或真实 API Key。"""

from __future__ import annotations

import copy
import json
import os
import random
import shutil
import sys
import tempfile
from types import SimpleNamespace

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

from agent.deep_plan import should_use_deep_plan  # noqa: E402
from agent.evaluation import (  # noqa: E402
    PERSONA_DIMENSIONS, REQUIRED_PERSONA_SCENARIOS, evaluate_hard_checks,
    evaluate_persona_cases, load_persona_cases, persona_llm_judge, persona_pairwise_judge,
    score_persona_answer, validate_persona_cases,
)
from agent.run_persona_benchmark import (  # noqa: E402
    build_paired_ab_summary, generate_live_ab_round, load_answers, summarize_generation,
)

_PASS = 0
_FAIL = 0


def check(name, condition, extra=""):
    global _PASS, _FAIL
    if condition:
        _PASS += 1
        print(f"  [PASS] {name}")
    else:
        _FAIL += 1
        print(f"  [FAIL] {name} -> {str(extra)[:400]}")


def _case(cid="t"):
    return {
        "id": cid,
        "version": 1,
        "cohort": "测试人群",
        "scenarios": ["银发慢游"],
        "request": {"city": "杭州", "days": 2, "stream": False},
        "require_source_tag": True,
        "hard_checks": [
            {"id": "city", "type": "contains_all", "values": ["西湖"], "label": "保留西湖"},
            {"id": "needs", "type": "contains_groups",
             "groups": [["老人", "银发"], ["休息", "少走路"]], "label": "适老需求"},
            {"id": "safe", "type": "forbidden_any", "values": ["潜水"], "label": "不安排潜水"},
            {"id": "days", "type": "day_count", "expected": 2, "label": "两天完整"},
        ],
        "dimension_expectations": {
            "persona_match": [["老人", "银发"], ["少走路", "步行"]],
            "pace_experience": [["休息", "轻松"]],
            "preference_coverage": [["文化"], ["美食"]],
            "executability": [["交通"], ["以官方", "预约"]],
            "personalization_explanation": [["考虑到"], ["适合"]],
            "content_usability": [["地图路线"], ["预算", "费用"]],
        },
        "reference": "适老、轻松且可执行",
    }


def _good_answer():
    return (
        "第1天：杭州西湖，老人少走路并安排休息，交通方便，考虑到老人适合轻松文化体验。"
        "第2天：室内文化与美食，地图路线明确，预算费用以官方为准，整体轻松。"
    )


def _judge_resp(content):
    return {"choices": [{"message": {"role": "assistant", "content": content}}]}


def test_dataset():
    print("\n[1] 数据集完整性与路由")
    cases = load_persona_cases()
    check("首版包含10条用例", len(cases) == 10, len(cases))
    check("每例都有独立骨架期望值", all("expected_skeleton" in case for case in cases))
    ids = [case["id"] for case in cases]
    check("用例ID唯一", len(ids) == len(set(ids)))
    scenarios = {scenario for case in cases for scenario in case["scenarios"]}
    check("覆盖全部指定场景", REQUIRED_PERSONA_SCENARIOS <= scenarios,
          sorted(REQUIRED_PERSONA_SCENARIOS - scenarios))
    check("每例均为非流式API请求", all(case["request"]["stream"] is False for case in cases))
    check("每例均包含六维期望", all(set(case["dimension_expectations"]) == set(PERSONA_DIMENSIONS)
                                    for case in cases))
    check("全部用例可触发深度规划", all(should_use_deep_plan(case["request"]) for case in cases),
          [case["id"] for case in cases if not should_use_deep_plan(case["request"])])
    duplicated = copy.deepcopy(cases)
    duplicated[1]["id"] = duplicated[0]["id"]
    try:
        validate_persona_cases(duplicated)
        check("重复ID会被拒绝", False)
    except ValueError:
        check("重复ID会被拒绝", True)
    missing_dimension = copy.deepcopy(cases)
    del missing_dimension[0]["dimension_expectations"]["executability"]
    try:
        validate_persona_cases(missing_dimension)
        check("缺少评分维度会被拒绝", False)
    except ValueError:
        check("缺少评分维度会被拒绝", True)


def test_hard_gate():
    print("\n[2] 硬门槛 pass/fail/unknown")
    case = _case()
    passed = evaluate_hard_checks(case, _good_answer())
    check("确定性检查全部通过", passed["status"] == "pass" and passed["zero_violation_verified"], passed)
    negated = evaluate_hard_checks(case, _good_answer() + "不安排潜水。")
    check("否定语境不误判禁项", negated["status"] == "pass", negated)
    forbidden = evaluate_hard_checks(case, _good_answer() + "第二天安排潜水。")
    check("实际出现禁项判失败", forbidden["status"] == "fail" and forbidden["violation_count"] == 1,
          forbidden)
    inconvenient = evaluate_hard_checks(case, _good_answer() + "交通不便，仍安排潜水。")
    check("普通含不字表述不会掩盖禁项", inconvenient["status"] == "fail", inconvenient)
    missing = evaluate_hard_checks(case, "第1天：老人休息。第2天：室内。")
    check("缺失必需内容判失败", missing["status"] == "fail", missing)
    chinese_days = dict(case["hard_checks"][3])
    day_case = {"hard_checks": [chinese_days]}
    check("支持中文天数标题", evaluate_hard_checks(day_case, "第一天：西湖。第二天：博物馆。")["status"] == "pass")
    check("少一天不能通过", evaluate_hard_checks(day_case, "第1天：西湖。")["status"] == "fail")
    manual_case = {"hard_checks": [{"id": "m", "type": "manual", "label": "现场无障碍",
                                    "reason": "需官方与人工核验"}]}
    unknown = evaluate_hard_checks(manual_case, "无障碍")
    check("人工项保持unknown", unknown["status"] == "unknown" and unknown["unknown_count"] == 1)
    check("unknown不宣称零违规", not unknown["zero_violation_verified"])


def test_scores_and_judge():
    print("\n[3] 六维代理评分与独立Judge")
    case = _case()
    result = score_persona_answer(case, _good_answer())
    check("完整示例六维代理分为1", result["rule_scores"]["mean"] == 1.0,
          result["rule_scores"])
    check("规则分明确标记代理方法", result["rule_scores"]["method"] == "heuristic_proxy")
    check("代理满分不等于语义质量已验证", not result["semantic_quality_verified"])
    failed = score_persona_answer(case, _good_answer() + "第二天安排潜水。")
    check("高分不能抵消硬违规", failed["rule_scores"]["mean"] == 1.0 and
          failed["hard_gate"]["status"] == "fail", failed)
    manual = copy.deepcopy(case)
    manual["hard_checks"].append({"id": "m", "type": "manual", "label": "现场条件",
                                  "reason": "需人工"})
    unknown = score_persona_answer(manual, _good_answer())
    check("高分不能抵消unknown", unknown["rule_scores"]["mean"] == 1.0 and
          unknown["hard_gate"]["status"] == "unknown")
    chinese_title = score_persona_answer(case, _good_answer() + "第一天安排已覆盖。")
    check("中文天数标题不误判极限词", chinese_title["rule_scores"]["generic"]["no_banned_terms"]["passed"])
    banned = score_persona_answer(case, _good_answer() + "这是最好的安排。")
    check("通用违规词规则仍然生效", not banned["rule_scores"]["generic"]["no_banned_terms"]["passed"])
    empty = score_persona_answer(case, "")
    check("空答复格式检查失败", not empty["rule_scores"]["generic"]["format"]["passed"])

    def good_judge(messages):
        assert "persona_match" in messages[0]["content"]
        return _judge_resp(json.dumps({
            "persona_match": 5, "pace_experience": 4, "preference_coverage": 3,
            "executability": 2, "personalization_explanation": 1,
            "content_usability": 5, "reason": "测试评审",
        }))

    judged = persona_llm_judge(case, _good_answer(), good_judge)
    check("Judge六维调用完成", judged["status"] == "completed" and
          len(judged["scores"]) == 6, judged)
    check("Judge分数正确归一化", judged["scores"]["persona_match"] == 1.0 and
          judged["scores"]["executability"] == 0.25, judged)
    judged_report = evaluate_persona_cases([case], {"t": _good_answer()}, judge_fn=good_judge)
    check("Judge均分独立汇总", judged_report["summary"]["judge_samples"] == 1 and
          judged_report["summary"]["mean_judge_scores"]["executability"] == 0.25,
          judged_report["summary"])
    malformed = persona_llm_judge(case, "答复", lambda messages: _judge_resp("无法评分"))
    check("Judge非JSON明确跳过", malformed["status"] == "skipped" and not malformed["scores"])
    errored = persona_llm_judge(case, "答复", lambda messages: {"error": "测试错误"})
    check("Judge错误不改变硬门槛", errored["status"] == "skipped" and
          evaluate_hard_checks(case, _good_answer())["status"] == "pass")


def test_answer_file_and_report():
    print("\n[4] 答案文件与分层报告")
    cases = load_persona_cases()
    answers = {case["id"]: f"{case['id']} 的完整保存答复。" for case in cases}
    tmp = tempfile.mkdtemp(prefix="st_persona_benchmark_test_")
    try:
        path = os.path.join(tmp, "answers.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(answers, f, ensure_ascii=False)
        loaded = load_answers(path, cases)
        check("完整答案文件可加载", loaded == answers)
        del answers[next(iter(answers))]
        with open(path, "w", encoding="utf-8") as f:
            json.dump(answers, f, ensure_ascii=False)
        try:
            load_answers(path, cases)
            check("缺失答案会被拒绝", False)
        except ValueError:
            check("缺失答案会被拒绝", True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    case = _case()
    report = evaluate_persona_cases([case], {"t": _good_answer()}, evaluation_mode="mock")
    check("报告保留评测模式", report["evaluation_mode"] == "mock")
    check("报告汇总硬门槛", report["summary"]["hard_gate"]["pass"] == 1 and
          report["summary"]["zero_violation_verified"] == 1)
    check("报告区分未采集人工与反馈", report["summary"]["human_samples"] == 0 and
          report["summary"]["user_feedback_samples"] == 0)
    check("未运行Judge单独标记", report["cases"][0]["critic"]["status"] == "not_run")
    check("报告不宣称语义质量已验证", not report["summary"]["semantic_quality_verified"])
    try:
        json.dumps(report, ensure_ascii=False)
        check("报告可序列化为JSON", True)
    except TypeError as exc:
        check("报告可序列化为JSON", False, exc)


def test_generation_summary():
    print("\n[5] 真实生成元数据分层汇总")
    valid_meta = {"passed": True, "parse_error": False, "critic_attempts": 1, "failure_reason": ""}
    invalid_meta = {"passed": False, "parse_error": True, "critic_attempts": 2,
                    "failure_reason": "critic_output_invalid"}
    attempts = [
        {"technical_succeeded": True, "deep_attempted": True, "deep_succeeded": True,
         "deep_meta": valid_meta, "fallback_reason": None, "data_elapsed_ms": 100,
         "data_source_status": {"weather": {"status": "fresh"}},
         "skeleton_checks": {key: True for key in ("city", "days", "crowd_type", "num_people", "date_consistent")},
         "scenario_weather_conflict": False},
        {"technical_succeeded": True, "deep_attempted": True, "deep_succeeded": False,
         "deep_meta": invalid_meta, "fallback_reason": "critic_output_invalid", "data_elapsed_ms": 200,
         "data_source_status": {"weather": {"status": "timeout"}},
         "skeleton_checks": {"city": True, "days": True, "crowd_type": False,
                             "num_people": False, "date_consistent": True},
         "scenario_weather_conflict": True},
    ]
    summary = summarize_generation(attempts)
    check("技术完成不等于深度发布", summary["technical_success_rate"] == 1.0 and
          summary["deep_publish_rate"] == 0.5, summary)
    check("Critic结构合法率独立计算", summary["critic_structural_valid_rate"] == 0.5 and
          summary["critic_pass_rate"] == 0.5, summary)
    check("回退原因与场景冲突计数", summary["legacy_fallback"] == 1 and
          summary["fallback_reasons"] == {"critic_output_invalid": 1} and
          summary["scenario_weather_conflicts"] == 1, summary)
    check("数据P95与来源状态汇总", summary["data_elapsed_p95_ms"] == 200 and
          summary["data_source_status_counts"] == {"fresh": 1, "timeout": 1}, summary)
    check("骨架逐字段与整体正确率", summary["skeleton_field_correct_rate"]["num_people"] == 0.5 and
          summary["skeleton_all_correct_rate"] == 0.5, summary)


def test_pairwise_judge():
    print("\n[6] 匿名配对 Judge 与位置交换")
    case = _case()
    control_answer = _good_answer() + "甲"
    experiment_answer = _good_answer() + "乙"
    seen = []

    def second_wins(messages):
        seen.append(messages)
        return _judge_resp(json.dumps({"winner": "2", "reason": "第二份更完整"}))

    direct = persona_pairwise_judge(case, control_answer, experiment_answer, second_wins)
    check("未交换时答复2映射为experiment", direct["status"] == "completed" and
          direct["winner"] == "experiment" and direct["answer_order"] == ["control", "experiment"], direct)
    prompt = "\n".join(message["content"] for message in seen[0])
    check("盲评提示不泄露链路身份", not any(
        identity in prompt for identity in ("Legacy", "多 Agent", "control", "experiment")), prompt[:500])

    swapped_messages = []

    def first_wins(messages):
        swapped_messages.append(messages)
        return _judge_resp(json.dumps({"winner": "1", "reason": "第一份更贴合"}))

    swapped = persona_pairwise_judge(
        case, control_answer, experiment_answer, first_wins, swap=True)
    payload = json.loads(swapped_messages[0][1]["content"])
    check("交换后答案位置确实对调", payload["答复1"].endswith("乙") and
          payload["答复2"].endswith("甲"), payload)
    check("交换后答复1仍映射为experiment", swapped["winner"] == "experiment" and
          swapped["answer_order"] == ["experiment", "control"], swapped)
    tie = persona_pairwise_judge(
        case, control_answer, experiment_answer,
        lambda messages: _judge_resp('{"winner":"tie","reason":"相当"}'))
    check("配对平局被保留", tie["status"] == "completed" and tie["winner"] == "tie", tie)
    invalid = persona_pairwise_judge(
        case, control_answer, experiment_answer,
        lambda messages: _judge_resp('{"winner":"3","reason":"非法"}'))
    check("非法胜者明确跳过", invalid["status"] == "skipped" and "winner" not in invalid, invalid)
    malformed = persona_pairwise_judge(
        case, control_answer, experiment_answer, lambda messages: _judge_resp("无法评审"))
    check("非JSON不中断批量评测", malformed["status"] == "skipped" and
          malformed["answer_order"] == ["control", "experiment"], malformed)


def test_ab_generation_snapshot_and_metering():
    print("\n[7] A/B 同快照、强制路由与调用计量")
    state = {"fetches": 0, "cache_disabled": [], "replayed": []}
    deep_module = SimpleNamespace(generate_deep_plan=lambda *args, **kwargs: {})

    def build_skeleton(data):
        return {
            "preferences": {"destination": data["city"], "days": data["days"]},
            "schedule": [{"day": 1, "date": "待确认"}, {"day": 2, "date": "待确认"}],
        }

    def fetch_real_data(data):
        state["fetches"] += 1
        data["real_data_sources"] = {"weather": {"status": "fresh"}}
        data["real_data_elapsed_ms"] = 123
        data["candidate_pois"] = {"attractions": ["西湖", "龙井村"], "hotel": "便捷酒店"}
        data["plan_skeleton"]["candidate_pois"] = copy.deepcopy(data["candidate_pois"])
        for index, item in enumerate(data["plan_skeleton"]["schedule"]):
            item["candidate_poi"] = data["candidate_pois"]["attractions"][index]
            item["candidate_hotel"] = "便捷酒店"
        return "杭州天气快照"

    def original_llm(*args, **kwargs):
        return {"usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}

    class FakeClient:
        def post(self, path, json=None):
            payload = json
            payload["plan_skeleton"] = app_module.build_plan_skeleton(payload)
            app_module._fetch_plan_real_data(payload)
            state["replayed"].append({
                "candidate_pois": copy.deepcopy(payload.get("candidate_pois") or {}),
                "plan_skeleton": copy.deepcopy(payload.get("plan_skeleton") or {}),
            })
            state["cache_disabled"].append(app_module._get_llm_cache() is None)
            is_deep = app_module._get_deep_plan().should_use_deep_plan(payload)
            for _ in range(2 if is_deep else 1):
                app_module.call_llm([], skill_name="plan")
            body = {
                "success": True,
                "reply": _good_answer(),
                "route_mode": "deep" if is_deep else "legacy",
                "deep_attempted": is_deep,
                "deep_succeeded": False if is_deep else False,
                "fallback_reason": "constraint_validation" if is_deep else None,
                "deep_meta": {"passed": False, "critic_attempts": 1} if is_deep else {},
                "data_source_status": copy.deepcopy(payload.get("real_data_sources") or {}),
                "data_elapsed_ms": payload.get("real_data_elapsed_ms"),
                "plan_skeleton": copy.deepcopy(payload.get("plan_skeleton") or {}),
            }
            return SimpleNamespace(status_code=200, get_json=lambda silent=True: body)

    app_module = SimpleNamespace(
        app=SimpleNamespace(test_client=lambda: FakeClient()),
        _fetch_plan_real_data=fetch_real_data,
        build_plan_skeleton=build_skeleton,
        build_plan_fallback=lambda error, data: build_skeleton(data),
        _get_deep_plan=lambda: deep_module,
        _get_llm_cache=lambda: object(),
        call_llm=original_llm,
    )
    seed = 37
    expected_rng = random.Random(seed)
    expected_order = ["control", "experiment"]
    expected_rng.shuffle(expected_order)
    expected_swap = expected_rng.random() < 0.5
    pairs = generate_live_ab_round([_case("ab")], app_module, 2, random.Random(seed))
    pair = pairs[0]
    control = pair["control"]["generation"]
    experiment = pair["experiment"]["generation"]
    check("每对只真实抓取一次数据", state["fetches"] == 1, state)
    check("执行顺序和盲评位置可按种子复现", pair["generation_order"] == expected_order and
          pair["judge_swap"] == expected_swap, pair["generation_order"])
    check("两臂重放同一数据快照", control["shared_data_sha256"] == experiment["shared_data_sha256"] ==
          pair["shared_data"]["sha256"] and control["data_source_status"] ==
          experiment["data_source_status"] == {"weather": {"status": "fresh"}}, pair)
    check("候选 POI 进入共享快照并原样重放", len(state["replayed"]) == 2 and all(
        item["candidate_pois"] == pair["shared_data"]["candidate_pois"] and
        item["plan_skeleton"] == pair["shared_data"]["plan_skeleton"] for item in state["replayed"]),
        state["replayed"])
    check("公平性核对实际候选与骨架哈希", pair["fairness"]["same_candidate_pois"] and
          pair["fairness"]["same_plan_skeleton"] and
          control["plan_skeleton_sha256"] == experiment["plan_skeleton_sha256"] ==
          pair["shared_data"]["plan_skeleton_sha256"], pair["fairness"])
    check("共享快照包含逐日候选安排", [item.get("candidate_poi") for item in
          pair["shared_data"]["plan_skeleton"]["schedule"]] == ["西湖", "龙井村"],
          pair["shared_data"]["plan_skeleton"])
    check("生成期间禁用语义缓存", len(state["cache_disabled"]) == 2 and all(state["cache_disabled"]),
          state)
    check("A组确为Legacy且B组确为深度尝试", control["route_mode"] == "legacy" and
          not control["deep_attempted"] and experiment["route_mode"] == "deep" and
          experiment["deep_attempted"], pair)
    check("深度回退仍保留为公平B组样本", pair["fair_pair"] and not experiment["deep_succeeded"] and
          experiment["fallback_reason"] == "constraint_validation", pair["fairness"])
    check("两臂LLM调用分别计量", control["llm_calls"] == 1 and experiment["llm_calls"] == 2,
          {"control": control["llm_calls"], "experiment": experiment["llm_calls"]})
    check("Token按实际调用累计", control["token_usage"]["total_tokens"] == 15 and
          experiment["token_usage"]["total_tokens"] == 30,
          {"control": control["token_usage"], "experiment": experiment["token_usage"]})


def test_paired_ab_statistics():
    print("\n[8] 配对差值、Bootstrap、硬门槛与成本")

    def result(case_id, round_index, score, gate, latency, calls, tokens):
        return {
            "case_id": case_id, "round": round_index,
            "critic": {"status": "completed", "scores": {name: score for name in PERSONA_DIMENSIONS}},
            "hard_gate": {"status": gate},
            "generation": {
                "technical_succeeded": True, "response_elapsed_ms": latency,
                "llm_calls": calls,
                "token_usage": {"prompt_tokens": tokens, "completion_tokens": tokens,
                                "total_tokens": tokens},
            },
        }

    pairs = [
        {"case_id": "a", "round": 1, "fair_pair": True,
         "pairwise_judge": {"status": "completed", "winner": "experiment"}},
        {"case_id": "b", "round": 1, "fair_pair": True,
         "pairwise_judge": {"status": "completed", "winner": "tie"}},
        {"case_id": "c", "round": 1, "fair_pair": False,
         "pairwise_judge": {"status": "completed", "winner": "control"}},
    ]
    control_results = [
        result("a", 1, 0.5, "pass", 100, 1, 10),
        result("b", 1, 0.25, "fail", 300, 1, 20),
        result("c", 1, 0.0, "fail", 9999, 99, 999),
    ]
    experiment_results = [
        result("a", 1, 0.75, "pass", 200, 3, 30),
        result("b", 1, 0.75, "pass", 400, 3, 40),
        result("c", 1, 1.0, "pass", 9999, 99, 999),
    ]
    summary = build_paired_ab_summary(pairs, control_results, experiment_results, 20261125)
    check("只将公平配对纳入效果统计", summary["pairs"] == 3 and summary["valid_pairs"] == 2 and
          summary["excluded_unfair_pairs"] == [{"case_id": "c", "round": 1}], summary)
    check("总体及六维Delta按配对计算", summary["judge_overall"]["control_mean"] == 0.375 and
          summary["judge_overall"]["experiment_mean"] == 0.75 and
          summary["judge_overall"]["delta"] == 0.375 and
          summary["judge_dimensions"]["executability"]["delta"] == 0.375, summary["judge_overall"])
    repeated = build_paired_ab_summary(pairs, control_results, experiment_results, 20261125)
    check("Bootstrap区间正且可复现", summary["judge_overall"]["delta_ci95"][0] > 0 and
          summary["judge_overall"]["delta_ci95"] == repeated["judge_overall"]["delta_ci95"],
          summary["judge_overall"]["delta_ci95"])
    check("匿名胜平负单独汇总", summary["pairwise_preferences"]["experiment_win"] == 1 and
          summary["pairwise_preferences"]["control_win"] == 0 and
          summary["pairwise_preferences"]["tie"] == 1 and
          summary["pairwise_preferences"]["completed"] == 2, summary["pairwise_preferences"])
    check("硬门槛通过率差值正确", summary["hard_gate"]["verified_pass_rate"] ==
          {"control": 0.5, "experiment": 1.0} and
          summary["hard_gate"]["verified_pass_rate_delta"] == 0.5, summary["hard_gate"])
    check("正CI且硬门槛不退化才支持多Agent优势", summary["multi_agent_advantage_supported"] and
          summary["conclusion"] == "multi_agent_better", summary["conclusion"])
    check("响应耗时和调用成本仅统计公平配对", summary["operational"]["control"]["response_p50_ms"] == 100 and
          summary["operational"]["control"]["response_p95_ms"] == 300 and
          summary["operational"]["experiment"]["llm_calls_total"] == 6 and
          summary["operational"]["control"]["token_usage_total"]["total_tokens"] == 30 and
          summary["operational"]["experiment"]["token_usage_total"]["total_tokens"] == 70,
          summary["operational"])
    check("延迟明确排除共同数据预抓取", all(
        summary["operational"][arm]["latency_scope"] == "excludes_shared_data_prefetch"
        for arm in ("control", "experiment")))
    check("人工和用户反馈保持未采集", summary["human_samples"] == 0 and
          summary["user_feedback_samples"] == 0)
    try:
        build_paired_ab_summary(pairs, control_results, experiment_results[:-1], 20261125)
        check("缺失配对结果会被拒绝", False)
    except ValueError as exc:
        check("缺失配对结果会被拒绝", "case_id+round" in str(exc), exc)


def main():
    print("=" * 64)
    print("分人群行程基准离线测试")
    print("=" * 64)
    test_dataset()
    test_hard_gate()
    test_scores_and_judge()
    test_answer_file_and_report()
    test_generation_summary()
    test_pairwise_judge()
    test_ab_generation_snapshot_and_metering()
    test_paired_ab_statistics()
    print("\n" + "=" * 64)
    print(f"结果: {_PASS} passed, {_FAIL} failed")
    print("=" * 64)
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
