# -*- coding: utf-8 -*-
"""规划取数链路测试（美团已移除）。

覆盖：
  1. 天气超时保护；
  2. 天气正常返回；
  3. 聚美景点补门票；
  4. 美食注入；
  5. 酒店明确标为「外部源已移除」；
  6. 命名 POI 与目标日期进入上下文。
"""

from __future__ import annotations

import os
import sys
import time

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
for p in (_HERE, _ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ["SMARTTOURISM_DB"] = os.path.join(_ROOT, "data", "_test_plan_timeout.db")
os.environ.setdefault("SMARTTOURISM_MEMORY", "0")
os.environ.setdefault("SMARTTOURISM_LLM_CACHE", "0")

import app as A  # noqa: E402

_PASS = 0
_FAIL = 0


def check(name, cond, extra=""):
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  [PASS] {name}")
    else:
        _FAIL += 1
        print(f"  [FAIL] {name}" + (f"  ({extra})" if extra else ""))


class FakeWeather:
    def __init__(self, delay=0.01):
        self.delay = delay

    def is_configured(self):
        return True

    def execute(self, payload):
        time.sleep(self.delay)
        return {"status": "1"}

    def format_for_llm(self, result):
        return "天气：晴，25℃"


class FakeScenic:
    def is_configured(self):
        return True

    def execute(self, payload):
        return {"status": "ok", "attractions": [{
            "name": "宋城", "address": "杭州市西湖区之江路148号", "level": "4A",
            "open_time": "9:00-21:00", "tickets": ["成人票约300元"], "summary": "宋城",
        }]}

    def format_for_llm(self, result):
        names = "、".join(item.get("name", "") for item in result.get("attractions") or [])
        return f"景点参考：{names}"


class FakeFood:
    def is_configured(self):
        return True

    def execute(self, payload):
        return {"status": "ok", "area": "杭州", "meals": [
            {"name": "东坡肉", "description": "杭州名菜"}]}

    def format_for_llm(self, result):
        return "杭州美食：东坡肉"


class FakeLocal:
    def execute(self, payload):
        return {"status": "ok", "scenic_spots": [
            {"name": "西湖"}, {"name": "龙井村"}, {"name": "灵隐寺"}],
            "hotels": [{"name": "便捷酒店", "price_range": "200-300"}]}


class FakeRegistry:
    def __init__(self, weather_delay=0.01, scenic=True, food=True):
        self.weather = FakeWeather(weather_delay)
        self.scenic = FakeScenic() if scenic else None
        self.food = FakeFood() if food else None
        self.local = FakeLocal()

    def get(self, name):
        return {
            "amap_weather": self.weather,
            "aliyun_scenic": self.scenic,
            "aliyun_food": self.food,
            "local_knowledge": self.local,
        }.get(name)


def named_request():
    return {
        "city": "杭州", "days": 2, "budget": "经济型", "start_date": "2026-12-01",
        "candidate_pois": {"attractions": ["宋城", "灵隐寺"], "hotel": "便捷酒店"},
        "plan_skeleton": {
            "preferences": {"start_date": "2026-12-01"},
            "schedule": [{"day": 1}, {"day": 2}],
        },
    }


def main():
    print("=" * 56)
    print("规划取数链路测试（无美团）")
    print("=" * 56)
    old_registry = A.registry
    old_timeout = os.environ.get("SMARTTOURISM_PLAN_DATA_TIMEOUT")
    try:
        # 1) 天气超时
        os.environ["SMARTTOURISM_PLAN_DATA_TIMEOUT"] = "0.1"
        A.registry = FakeRegistry(weather_delay=0.8, scenic=False, food=False)
        slow_data = {"city": "杭州", "days": 2}
        t0 = time.time()
        text = A._fetch_plan_real_data(slow_data)
        elapsed = time.time() - t0
        sources = slow_data.get("real_data_sources", {})
        check("天气超时被截断（<0.7s）", elapsed < 0.7, f"{elapsed:.2f}s")
        check("天气超时有提示", "天气数据不可用：获取超时" in text, text[:200])
        check("天气状态为 timeout", sources.get("weather", {}).get("status") == "timeout", sources)
        check("门票无源标 unavailable", sources.get("ticket", {}).get("status") == "unavailable", sources)
        check("酒店明确标 unavailable", sources.get("hotel", {}).get("status") == "unavailable", sources)
        check("美团已从上下文移除", "美团" not in text, text[:300])
        check("酒店无数据提示存在", "酒店数据不可用" in text, text[:300])

        # 2) 天气正常 + 无景点/美食
        os.environ["SMARTTOURISM_PLAN_DATA_TIMEOUT"] = "5"
        A.registry = FakeRegistry(scenic=False, food=False)
        fast_data = {"city": "杭州", "days": 2}
        fast_text = A._fetch_plan_real_data(fast_data)
        fast_sources = fast_data.get("real_data_sources", {})
        check("天气进入上下文", "天气：晴" in fast_text, fast_text[:200])
        check("天气标 fresh", fast_sources.get("weather", {}).get("status") == "fresh", fast_sources)
        check("无美团调用痕迹", "美团" not in fast_text, fast_text[:300])
        check("整体耗时可观测", 0 <= fast_data.get("real_data_elapsed_ms", -1) < 5000,
              fast_data.get("real_data_elapsed_ms"))

        # 3) 命名 POI + 聚美景点 + 美食
        A.registry = FakeRegistry()
        named_data = named_request()
        named_text = A._fetch_plan_real_data(named_data)
        named_sources = named_data["real_data_sources"]
        check("命名景点进入上下文", "宋城" in named_text and "灵隐寺" in named_text, named_text[:300])
        check("目标日期进入上下文", "2026-12-01" in named_text, named_text[:300])
        check("聚美门票标 stale", named_sources.get("ticket", {}).get("status") == "stale", named_sources)
        check("聚美来源可追溯", named_sources.get("ticket", {}).get("source") == "aliyun_scenic", named_sources)
        check("美食进入上下文", "东坡肉" in named_text, named_text[:300])
        check("美食标 fresh", named_sources.get("food", {}).get("status") == "fresh", named_sources)
        check("酒店无外部价格", named_sources.get("hotel", {}).get("source") == "flyai_hotel", named_sources)
        check("候选 POI 同步骨架", named_data["plan_skeleton"]["candidate_pois"]["attractions"] == ["宋城", "灵隐寺"],
              named_data["plan_skeleton"].get("candidate_pois"))
    finally:
        A.registry = old_registry
        if old_timeout is None:
            os.environ.pop("SMARTTOURISM_PLAN_DATA_TIMEOUT", None)
        else:
            os.environ["SMARTTOURISM_PLAN_DATA_TIMEOUT"] = old_timeout
        for suffix in ("", "-wal", "-shm"):
            try:
                p = os.path.join(_ROOT, "data", "_test_plan_timeout.db") + suffix
                if os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass

    print(f"\n{'=' * 56}\n规划取数: {_PASS} passed / {_FAIL} failed\n{'=' * 56}")
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
