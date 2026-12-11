# -*- coding: utf-8 -*-
"""容量预检与兜底升级回归：7 天 / 6 候选不得再出现「待确认」占位景点。

运行： python server/test_plan_capacity.py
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
_ROOT = os.path.dirname(_HERE)
for _path in (_HERE, _ROOT):
    if _path not in sys.path:
        sys.path.insert(0, _path)

os.environ["SMARTTOURISM_DB"] = os.path.join(_ROOT, "data", "_test_plan_capacity.db")
os.environ.setdefault("SMARTTOURISM_MEMORY", "0")
os.environ.setdefault("SMARTTOURISM_LLM_CACHE", "0")
_DB = os.environ["SMARTTOURISM_DB"]
for _suffix in ("", "-wal", "-shm"):
    try:
        os.remove(_DB + _suffix)
    except OSError:
        pass

import app as A  # noqa: E402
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


HANGZHOU = [
    ("西湖风景名胜区", "免费"), ("灵隐寺+飞来峰", "飞来峰45元+灵隐寺30元"),
    ("宋城", "320元(含演出)"), ("西溪国家湿地公园", "80元"),
    ("杭州动物园", "20元"), ("中国丝绸博物馆", "免费"),
]


class FakeLocal:
    def execute(self, params):
        if str(params.get("city") or "") not in ("杭州",):
            return {"status": "ok", "scenic_spots": [], "hotels": []}
        return {
            "status": "ok",
            "scenic_spots": [{"name": name, "ticket": ticket, "level": "5A", "duration": "3h"}
                             for name, ticket in HANGZHOU],
            "hotels": [{"name": "测试酒店", "price_range": "300-600"}],
        }


class FakeRegistry:
    def __init__(self, amap=None):
        self.amap = amap

    def get(self, name):
        if name == "local_knowledge":
            return FakeLocal()
        if name == "amap_poi":
            return self.amap
        return None


class FakeAmap:
    def is_configured(self):
        return True

    def execute(self, params):
        return {"status": "ok", "results": [
            {"name": "京杭大运河杭州段", "type": "风景名胜;旅游景点"},
            {"name": "湘湖", "type": "风景名胜;旅游景点"},
            {"name": "某酒店", "type": "住宿服务"},
        ]}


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


def test_capacity_detection():
    print("\n[1] 候选提取与容量判定")
    with patched(registry=FakeRegistry()):
        data = {"city": "杭州", "days": 7, "budget": "budget"}
        A._prepare_plan_candidates(data)
    capacity = data.get("plan_capacity") or {}
    check("本地库 6 个候选被识别", capacity.get("available") == 6, capacity)
    check("7 天需要 1 个自由日", capacity.get("free_days") == 1, capacity)
    check("候选详情带门票", (data.get("candidate_details") or {}).get("宋城", {}).get("ticket") ==
          "320元(含演出)", data.get("candidate_details"))

    decision = A._plan_capacity_decision(data)
    check("差 1 天走自由日而不是拒绝", decision.get("action") == "free_days" and
          decision.get("free_days") == [7], decision)
    check("自由日写回请求", data.get("capacity_free_days") == [7], data.get("capacity_free_days"))

    severe = {"days": 7, "available": 3, "free_days": 4}
    check("差太多天要求用户选择", A._plan_capacity_decision(
        {"plan_capacity": severe}).get("action") == "clarify")
    check("候选充足直接放行", A._plan_capacity_decision(
        {"plan_capacity": {"days": 7, "available": 9, "free_days": 0}}).get("action") == "allow")


def test_capacity_expansion():
    print("\n[2] 高德 POI 扩充候选")
    with patched(registry=FakeRegistry(amap=FakeAmap())):
        data = {"city": "杭州", "days": 7, "budget": "budget"}
        A._prepare_plan_candidates(data)
    capacity = data.get("plan_capacity") or {}
    names = (data.get("candidate_pois") or {}).get("attractions") or []
    check("扩充后不再缺天", capacity.get("free_days") == 0, capacity)
    check("新增了真实景点", "京杭大运河杭州段" in names and "湘湖" in names, names)
    check("酒店类结果被过滤", "某酒店" not in names, names)

    # 高德对无法识别的城市会静默回退到默认城市；不能把北京景点当成该城市的候选。
    with patched(registry=FakeRegistry(amap=FakeAmap())):
        unknown = {"city": "测试不存在城市", "days": 7}
        A._prepare_plan_candidates(unknown)
    check("未知城市不接收异地候选", (unknown.get("candidate_pois") or {}).get("attractions") == [],
          unknown.get("candidate_pois"))
    check("未知城市进入容量拒绝", A._plan_capacity_decision(unknown).get("action") == "clarify",
          A._plan_capacity_decision(unknown))


def test_floor_upgrade():
    print("\n[3] 兜底模板：门票可用、自由日不再占位")
    data = {
        "days": 7, "transport_mode": "transit",
        "candidate_pois": {"attractions": [name for name, _ in HANGZHOU], "hotel": "测试酒店"},
        "candidate_details": {name: {"ticket": ticket, "source": "本地知识库"}
                              for name, ticket in HANGZHOU},
        "capacity_free_days": [7],
    }
    with patched(_get_deep_plan=lambda: D):
        reply, report = A._legacy_execution_floor(data, {"errors": ["mock"]})
    check("不再出现待确认占位景点", "第7天核心景点" not in reply and "核心景点（待确认）" not in reply,
          reply[:300])
    check("第 7 天改为自由活动", "第7天 · 自由活动" in reply and "城市漫步·自由活动" in reply)
    check("使用本地门票并标来源", "320元" in reply and "来源：本地知识库" in reply)
    check("给出门票合计", "已核验门票合计约" in reply, reply[:200])
    check("交通不再是「单日单点无移动」", "单日单点" not in reply and "酒店 → 西湖风景名胜区" in reply)
    check("兜底自身无硬错误", not report.get("errors"), report)
    check("兜底标注容量信息", (report.get("capacity_floor") or {}).get("free_days") == [7],
          report.get("capacity_floor"))


def _fact(value="免费", status="verified", source="本地知识库"):
    return {"value": value, "status": status, "source": source}


def _item(name, start="09:00", end="11:00", duration=120):
    return {
        "name": name, "category": "景点", "planned_start": start, "planned_end": end,
        "visit_duration_min": duration,
        "ticket": _fact(), "opening": _fact("06:00-22:00"),
        "reservation": _fact("无需预约"), "session": _fact("不适用"),
        "accessibility": "有无障碍通道", "backup": "雨天改室内",
    }


def _seven_day_plan():
    names = [name for name, _ in HANGZHOU] + ["不存在的编造景点"]
    daily = []
    for day, name in enumerate(names, 1):
        daily.append({
            "day": day, "date": "待确认", "theme": f"第{day}天",
            "items": [_item(name)],
            "transport_legs": [],
            "special_support": "按体力安排",
            "cost_min": 100, "cost_max": 200, "cost_note": "AI推断参考区间",
        })
    return D.ScenePlan.model_validate({
        "sections": [{"items": [f"第{i + 1}章内容"]} for i in range(10)],
        "daily_plans": daily,
        "map_route": ["西湖风景名胜区", "灵隐寺+飞来峰"],
    })


def test_enforce_free_days():
    print("\n[4] 结构化计划强制自由日")
    plan = _seven_day_plan()
    enforced = D.enforce_capacity_free_days(plan, {"capacity_free_days": [7]})
    day7 = enforced.daily_plans[-1]
    check("编造景点被替换", all("不存在的编造景点" != item.name for item in day7.items), day7.items)
    check("自由日活动落地", any("自由活动" in item.name for item in day7.items), day7.items)
    check("自由日不再有交通段", day7.transport_legs == [])
    check("地图路线重建为真实景点", "不存在的编造景点" not in enforced.map_route and
          len(enforced.map_route) >= 2, enforced.map_route)
    report = D.validate_executability(enforced, {"days": 7, "capacity_free_days": [7]})
    check("强制后无路线/天数硬错误", not [error for error in report["errors"]
                                        if "route" in error or "days" in error], report["errors"])


def test_api_capacity_response():
    print("\n[5] 接口层：严重不足时先问用户")
    A.API_CONFIG["api_key"] = "test-key"
    A._PLAN_RATE_BUCKETS.clear()
    client = A.app.test_client()

    def fake_data(data):
        data["plan_capacity"] = {"days": 7, "available": 2, "free_days": 5}
        return ""

    with patched(
        _fetch_plan_real_data=fake_data,
        validate_plan_params=lambda data: {"valid": True, "missing": [], "clarification": ""},
        build_plan_skeleton=lambda data: {},
        call_llm=lambda *a, **k: (_ for _ in ()).throw(AssertionError("容量不足不应调模型")),
    ):
        response = client.post("/api/plan", json={
            "city": "杭州", "days": 7, "relationship": "friends", "stream": False})
    body = response.get_json()
    check("返回容量选择而不是硬生成", body.get("need_capacity_choice") is True and
          body.get("route_mode") == "capacity_guard", body)
    check("给出可执行建议", "改为 2 天" in body.get("reply", "") and
          "自由活动" in body.get("reply", ""), body.get("reply"))
    check("不标深度成功", body.get("deep_attempted") is False and
          body.get("deep_succeeded") is False, body)


def main():
    print("=" * 60)
    print("规划容量与兜底测试")
    print("=" * 60)
    test_capacity_detection()
    test_capacity_expansion()
    test_floor_upgrade()
    test_enforce_free_days()
    test_api_capacity_response()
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
