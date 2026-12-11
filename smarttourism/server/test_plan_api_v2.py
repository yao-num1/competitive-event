# -*- coding: utf-8 -*-
"""规划接口 v2 能力测试：结构化计划、确定性 patch、限流、幂等、停止与阶段事件。

运行： python server/test_plan_api_v2.py
"""

from __future__ import annotations

import json
import os
import sys

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
for _path in (_HERE, _ROOT):
    if _path not in sys.path:
        sys.path.insert(0, _path)

_DB = os.path.join(_ROOT, "data", "_test_plan_api_v2.db")
os.environ["SMARTTOURISM_DB"] = _DB
os.environ.setdefault("SMARTTOURISM_MEMORY", "0")
os.environ.setdefault("SMARTTOURISM_LLM_CACHE", "0")
for _suffix in ("", "-wal", "-shm"):
    try:
        os.remove(_DB + _suffix)
    except OSError:
        pass

import app as A  # noqa: E402
import database as db  # noqa: E402
from agent import deep_plan as D  # noqa: E402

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


def _txt(content):
    return {"choices": [{"message": {"role": "assistant", "content": content}}]}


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


def _plan_payload(days=2):
    pairs = [("西湖", "龙井村"), ("孤山", "中国茶叶博物馆"), ("南宋御街", "清河坊")]
    daily = []
    for day in range(1, days + 1):
        first, second = pairs[min(day - 1, len(pairs) - 1)]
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
    return {
        "sections": [{"items": [f"第{i + 1}章内容"]} for i in range(10)],
        "daily_plans": daily,
        "map_route": ["西湖", "龙井村"],
    }


def _fake_deep(should=True, meta=None, reply="深度行程"):
    def generate(*args, **kwargs):
        event = kwargs.get("on_event")
        if event:
            event("validate", {"status": "passed", "error_count": 0})
        return {"reply": reply, "blocked": False, "meta": dict(meta or {"passed": True})}
    return A.SimpleNamespace if False else type("Deep", (), {
        "should_use_deep_plan": lambda self, data: should,
        "generate_deep_plan": staticmethod(generate),
    })()


def _patches(deep, llm):
    return {
        "_get_deep_plan": lambda: deep,
        "validate_plan_params": lambda data: {"valid": True, "missing": [], "clarification": ""},
        "build_plan_skeleton": lambda data: {"test": True},
        "_fetch_plan_real_data": lambda data: "实时数据",
        "build_scene_plan_messages": lambda data: [
            {"role": "system", "content": "规则"}, {"role": "user", "content": "杭州两日"}],
        "call_llm": llm,
    }


class patched:
    def __init__(self, **changes):
        self.changes = changes
        self.old = {}

    def __enter__(self):
        for name, value in self.changes.items():
            self.old[name] = getattr(A, name)
            setattr(A, name, value)
        return self

    def __exit__(self, *exc):
        for name, value in self.old.items():
            setattr(A, name, value)
        return False


def _reset_limits():
    A._PLAN_RATE_BUCKETS.clear()
    A._PLAN_IDEMPOTENCY_CACHE.clear()
    A._PLAN_CANCELS.clear()


def _client():
    A.API_CONFIG["api_key"] = "test-key"
    return A.app.test_client()


def test_structured_response_and_persistence():
    print("\n[1] 深度成功：结构化计划回传 + 落库")
    _reset_limits()
    client = _client()
    payload = _plan_payload()
    deep = _fake_deep(meta={"passed": True, "plan_json": payload,
                            "execution_report": {"status": "passed", "errors": []},
                            "node_timings": {"draft": 12}})
    with patched(**_patches(deep, lambda *a, **k: _txt("不应回退"))):
        response = client.post("/api/plan", json={
            "city": "杭州", "days": 4, "relationship": "family", "stream": False})
    body = response.get_json()
    check("返回结构化计划", isinstance(body.get("plan"), dict) and
          body["plan"]["map_route"] == ["西湖", "龙井村"], body.get("plan"))
    check("plan_id 稳定", bool(body.get("plan_id")), body.get("plan_id"))
    check("节点耗时透传", body.get("node_timings", {}).get("draft") == 12, body.get("node_timings"))
    row = db.get_itinerary(body["plan_id"]) if body.get("plan_id") else None
    check("结构化计划已落库", bool(row) and "map_route" in (row or {}).get("route_json", ""),
          row and row.get("route_json", "")[:80])


def test_patch_route():
    print("\n[2] 确定性修改：不调模型、拒绝新错误")
    _reset_limits()
    client = _client()
    payload = _plan_payload()

    def forbidden(*args, **kwargs):
        raise AssertionError("patch 不应调用模型")

    with patched(**_patches(_fake_deep(False), forbidden)):
        response = client.post("/api/plan", json={
            "patch": [{"op": "set_theme", "day": 1, "theme": "园林日"},
                      {"op": "set_budget_tier", "tier": "经济"}],
            "previous_plan_json": payload, "stream": False,
        })
    body = response.get_json()
    check("patch 返回成功", response.status_code == 200 and body.get("route_mode") == "patch", body)
    check("修改已生效", body["plan"]["daily_plans"][0]["theme"] == "园林日" and
          body["plan"]["daily_plans"][0]["cost_max"] < 200, body.get("plan", {}).get("daily_plans"))
    check("返回结构化计划与执行结论", isinstance(body.get("plan"), dict) and
          isinstance(body.get("executability"), dict), body)
    check("patch 落库复用同一 plan_id", bool(body.get("plan_id")) and
          db.get_itinerary(body["plan_id"]) is not None, body.get("plan_id"))

    bad = client.post("/api/plan", json={
        "patch": [{"op": "set_map_route", "points": ["西湖", "苏州"]}],
        "previous_plan_json": payload, "stream": False,
    })
    bad_body = bad.get_json()
    check("非法修改整体拒绝", bad.status_code == 400 and
          bad_body.get("error_code") == "patch_rejected" and bad_body.get("errors"), bad_body)

    missing = client.post("/api/plan", json={
        "patch": [{"op": "set_theme", "day": 1, "theme": "x"}], "stream": False})
    check("缺少原计划明确报错", missing.status_code == 400 and
          missing.get_json().get("error_code") == "patch_plan_missing", missing.get_json())


def test_rate_limit_and_idempotency():
    print("\n[3] 限流与显式幂等")
    _reset_limits()
    client = _client()
    calls = []

    def llm(*args, **kwargs):
        calls.append(1)
        return _txt("legacy body")

    old_limit = os.environ.get("SMARTTOURISM_PLAN_RATE_LIMIT")
    os.environ["SMARTTOURISM_PLAN_RATE_LIMIT"] = "2"
    try:
        with patched(**_patches(_fake_deep(False), llm)):
            first = client.post("/api/plan", json={
                "city": "杭州", "days": 2, "relationship": "family", "stream": False})
            second = client.post("/api/plan", json={
                "city": "杭州", "days": 2, "relationship": "family", "stream": False})
            third = client.post("/api/plan", json={
                "city": "杭州", "days": 2, "relationship": "family", "stream": False})
        check("额度内正常返回", first.status_code == 200 and second.status_code == 200)
        check("超限返回 429 与 retry_after", third.status_code == 429 and
              third.get_json().get("retry_after") and third.headers.get("Retry-After"),
              third.get_json())
    finally:
        if old_limit is None:
            os.environ.pop("SMARTTOURISM_PLAN_RATE_LIMIT", None)
        else:
            os.environ["SMARTTOURISM_PLAN_RATE_LIMIT"] = old_limit
        _reset_limits()

    calls.clear()
    with patched(**_patches(_fake_deep(False), llm)):
        r1 = client.post("/api/plan", json={
            "city": "杭州", "days": 2, "relationship": "family",
            "idempotency_key": "same-key", "stream": False})
        r2 = client.post("/api/plan", json={
            "city": "杭州", "days": 2, "relationship": "family",
            "idempotency_key": "same-key", "stream": False})
    check("相同幂等键复用结果", r2.get_json().get("idempotent_replay") is True and
          len(calls) == 1, (len(calls), r2.get_json().get("idempotent_replay")))
    check("复用结果内容一致", r1.get_json().get("reply") == r2.get_json().get("reply"))


def test_stop_endpoint():
    print("\n[4] 停止接口")
    _reset_limits()
    client = _client()
    event = A._register_plan_cancel("plan-stop-1")
    response = client.post("/api/plan/stop", json={"plan_id": "plan-stop-1"})
    body = response.get_json()
    check("命中并置位取消事件", body.get("found") is True and event.is_set(), body)
    miss = client.post("/api/plan/stop", json={"plan_id": "missing"}).get_json()
    check("未命中不报错", miss.get("success") is True and miss.get("found") is False, miss)
    check("空 plan_id 不炸", client.post("/api/plan/stop", json={}).status_code == 200)
    A._unregister_plan_cancel("plan-stop-1")


def test_sse_stage_and_plan_meta():
    print("\n[5] 流式阶段事件与结构化元数据")
    _reset_limits()
    client = _client()
    payload = _plan_payload()
    deep = _fake_deep(meta={"passed": True, "plan_json": payload,
                            "execution_report": {"status": "passed", "errors": []}})
    with patched(**_patches(deep, lambda *a, **k: _txt("不应回退"))):
        response = client.post("/api/plan", json={
            "city": "杭州", "days": 4, "relationship": "family", "stream": True})
        raw = response.get_data(as_text=True)
    frames = [json.loads(line[6:]) for line in raw.splitlines()
              if line.startswith("data: ") and line != "data: [DONE]"]
    stages = [frame for frame in frames if frame.get("type") == "plan_stage"]
    meta = next((frame["data"] for frame in frames if frame.get("type") == "plan_meta"), {})
    check("下发规划阶段事件", bool(stages) and stages[0]["data"]["stage"] == "validate", frames[:3])
    check("首帧仍是 thinking_status 且带 plan_id",
          frames[0].get("type") == "thinking_status" and frames[0]["data"].get("plan_id"),
          frames[:1])
    check("plan_meta 携带结构化计划", isinstance(meta.get("plan"), dict) and
          meta["plan"]["map_route"] == ["西湖", "龙井村"], meta.get("plan"))
    check("plan_meta 标记深度成功", meta.get("deep_succeeded") is True, meta.get("deep_succeeded"))
    check("正文与 DONE 合约保留", any(frame.get("content") for frame in frames) and
          "data: [DONE]" in raw)


def test_prompt_single_source():
    print("\n[6] prompt 与规则目录同源")
    messages = A.build_scene_plan_messages({
        "city": "杭州", "days": 2, "relationship": "senior",
        "weather_flags": ["降雨"], "special_needs": "老人",
    })
    system = messages[0]["content"]
    user = messages[1]["content"]
    from agent import plan_rules
    check("章节来自规则目录", all(title in system for title in plan_rules.SECTION_TITLES))
    check("约束带稳定规则 id", "R-DAILY" in system and "R-SENIOR" in system)
    check("新增规则进入 prompt", "R-OPENING" in system and "R-WEATHER" in system)
    check("天气推导约束进入用户消息", "天气推导约束" in user and "降雨" in user, user[-200:])


def test_weather_date_window():
    print("\n[7] 天气约束只在预报窗口内升级")
    from datetime import datetime, timedelta
    near = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
    far = (datetime.now() + timedelta(days=10)).strftime("%Y-%m-%d")
    check("近三天视为可硬约束", A._target_date_within_forecast(near) is True)
    check("远期不冒充预报", A._target_date_within_forecast(far) is False)
    check("待确认不算日期", A._target_date_within_forecast("待确认") is False)
    check("非法日期不抛错", A._target_date_within_forecast("2026-13-99") is False)


def main():
    print("=" * 60)
    print("规划接口 v2 测试")
    print("=" * 60)
    test_structured_response_and_persistence()
    test_patch_route()
    test_rate_limit_and_idempotency()
    test_stop_endpoint()
    test_sse_stage_and_plan_meta()
    test_prompt_single_source()
    test_weather_date_window()
    print("\n" + "=" * 60)
    print(f"结果：{_PASS} 通过 / {_FAIL} 失败")
    print("=" * 60)
    print(f"{_PASS} passed / {_FAIL} failed")
    for _suffix in ("", "-wal", "-shm"):
        try:
            os.remove(_DB + _suffix)
        except OSError:
            pass
    return 0 if not _FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
