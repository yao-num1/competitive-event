# -*- coding: utf-8 -*-
"""
SmartTourism · 行程数据增强（真实路径回填）
=============================================
规划里最容易被当成「真的」的假数据，是交通耗时：模型常写「打车约 20 分钟」并标
estimated，但它没有查过地图。项目里其实已有 `plugins/travel_cost.py`（高德
driving/walking/transit/bicycling 路径规划 + 费用），只是规划链路没接。

本模块只做一件事：把结构化行程里相邻活动的交通段，用高德路径规划回填成
`verified`；查不到/未配置/超时就保持原状（estimated/unknown），绝不假装已核实。

边界：
  - 已标 verified 的段不覆盖（尊重上游真实数据）；
  - 单次请求最多回填 max_legs 段，整体有超时预算，避免拖长首字；
  - 结果进程内缓存 TTL 10 分钟，同一城市相邻地点不重复打接口；
  - 插件缺失、异常、未配置一律降级为「跳过」，不影响主链路。
"""

from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Any, Dict, List, Optional, Tuple

_CACHE: Dict[Tuple[str, str, str, str], Tuple[float, Dict[str, Any]]] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 600.0
_CACHE_MAX = 256

_MODE_BY_TRANSPORT = {
    "taxi": "driving", "drive": "driving", "auto": "transit",
    "transit": "transit", "mix": "transit", "walk": "walking",
}


def _cache_get(key: Tuple[str, str, str, str]) -> Optional[Dict[str, Any]]:
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if not hit:
            return None
        ts, value = hit
        if time.time() - ts > _CACHE_TTL:
            _CACHE.pop(key, None)
            return None
        return dict(value)


def _cache_put(key: Tuple[str, str, str, str], value: Dict[str, Any]) -> None:
    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_MAX:
            # 简单淘汰：清掉最早的一半，避免无界增长
            for old_key in list(_CACHE.keys())[: _CACHE_MAX // 2]:
                _CACHE.pop(old_key, None)
        _CACHE[key] = (time.time(), dict(value))


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def _mode_for(data: Dict[str, Any]) -> str:
    return _MODE_BY_TRANSPORT.get(str((data or {}).get("transport_mode") or "auto").lower(),
                                  "transit")


def _cost_hint(mode: str, result: Dict[str, Any]) -> str:
    if mode == "driving":
        taxi = str(result.get("taxi_cost") or "").strip()
        return f"打车约{taxi}元" if taxi else "打车费用以平台为准"
    if mode == "transit":
        cost = str(result.get("transit_cost") or "").strip()
        return f"公交/地铁约{cost}元" if cost else "公交/地铁费用以现场为准"
    return "免费"


def _clean_place(value: str) -> str:
    """去掉括注/餐饮前缀，提升高德地名解析成功率。"""
    text = str(value or "").strip()
    text = re.sub(r"[（(][^）)]*[）)]", "", text).strip()
    text = re.sub(r"^(?:午餐|晚餐|早餐|酒店|住宿|民宿)\s*[:：]\s*", "", text).strip()
    return text


def _query_leg(plugin: Any, city: str, origin: str, destination: str,
               mode: str) -> Dict[str, Any]:
    key = (city, origin, destination, mode)
    cached = _cache_get(key)
    if cached is not None:
        return cached

    def _call(o: str, d: str, m: str) -> Dict[str, Any]:
        return plugin.execute({
            "action": "route", "city": city, "origin": o,
            "destination": d, "mode": m,
        })

    result = _call(origin, destination, mode)
    clean_origin, clean_dest = _clean_place(origin), _clean_place(destination)
    if (not isinstance(result, dict) or result.get("status") != "ok") \
            and (clean_origin != origin or clean_dest != destination):
        result = _call(clean_origin, clean_dest, mode)
        if isinstance(result, dict) and result.get("status") == "ok":
            result["_normalized_places"] = True
    # 公交/地铁规划常因站点数据缺失失败；用驾车路线兜底，至少给真实距离/时长，
    # 但必须把 mode 改为“打车/驾车”，不能把驾车时长冒充公交时长。
    if (not isinstance(result, dict) or result.get("status") != "ok") and mode != "driving":
        fallback = _call(clean_origin, clean_dest, "driving")
        if isinstance(fallback, dict) and fallback.get("status") == "ok":
            fallback["_fallback_mode"] = "driving"
            fallback["_normalized_places"] = True
            result = fallback
    if isinstance(result, dict) and result.get("status") == "ok":
        _cache_put(key, result)
    return result if isinstance(result, dict) else {"status": "error"}


def enrich_plan(plan: Any, data: Dict[str, Any], registry: Any = None,
                timeout: float = 20.0, max_legs: int = 30) -> Dict[str, Any]:
    """回填交通段；返回 {plan, report}，永不抛异常。"""
    report: Dict[str, Any] = {
        "status": "skipped", "attempted": 0, "verified": 0, "skipped": 0,
        "mode": _mode_for(data), "legs": [], "reasons": [],
    }
    try:
        plugin = registry.get("travel_cost") if registry is not None else None
    except Exception as exc:  # noqa: BLE001
        plugin = None
        report["reasons"].append(f"registry_error:{exc}")
    if plugin is None:
        report["status"] = "unavailable"
        report["reasons"].append("travel_cost 插件不可用")
        return {"plan": plan, "report": report}
    if not getattr(plugin, "amap_key", None):
        report["status"] = "not_configured"
        report["reasons"].append("未配置高德 Key")
        return {"plan": plan, "report": report}

    city = str((data or {}).get("city") or (data or {}).get("destination") or "").strip()
    mode = report["mode"]
    candidates: List[Tuple[Any, Any, str, str]] = []
    for daily in getattr(plan, "daily_plans", []) or []:
        for leg in getattr(daily, "transport_legs", []) or []:
            if getattr(leg, "duration_status", "") == "verified":
                continue
            origin, destination = str(leg.origin or "").strip(), str(leg.destination or "").strip()
            if not origin or not destination:
                continue
            candidates.append((daily, leg, origin, destination))
    candidates = candidates[:max(1, int(max_legs))]
    if not candidates:
        report["status"] = "nothing_to_verify"
        return {"plan": plan, "report": report}

    report["attempted"] = len(candidates)
    pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="plan-leg")
    try:
        futures = {
            pool.submit(_query_leg, plugin, city, origin, destination, mode):
            (daily, leg, origin, destination)
            for daily, leg, origin, destination in candidates
        }
        done, pending = wait(list(futures.keys()), timeout=max(0.1, float(timeout)))
        for future in done:
            daily, leg, origin, destination = futures[future]
            try:
                result = future.result()
            except Exception as exc:  # noqa: BLE001
                report["skipped"] += 1
                report["reasons"].append(f"{origin}->{destination}:query_error:{exc}")
                continue
            duration = result.get("duration")
            try:
                duration_min = int(round(float(duration)))
            except (TypeError, ValueError):
                duration_min = None
            if result.get("status") != "ok" or not duration_min:
                report["skipped"] += 1
                report["reasons"].append(f"{origin}->{destination}:{result.get('status')}")
                continue
            leg.duration_min = max(1, min(duration_min, 720))
            leg.duration_status = "verified"
            fallback_mode = result.get("_fallback_mode")
            actual_mode = fallback_mode or mode
            leg.mode = {"driving": "打车/驾车", "transit": "公交/地铁",
                        "walking": "步行", "bicycling": "骑行"}.get(actual_mode, leg.mode or actual_mode)
            leg.cost_hint = _cost_hint(actual_mode, result)
            leg.source = "高德路径规划（实时）" if not fallback_mode else "高德路径规划（驾车估算）"
            report["verified"] += 1
            if fallback_mode:
                report["reasons"].append(f"{origin}->{destination}:fallback_driving")
            if result.get("_normalized_places"):
                report["reasons"].append(f"{origin}->{destination}:normalized_places")
            report["legs"].append({
                "day": getattr(daily, "day", None), "from": origin, "to": destination,
                "mode": mode, "duration_min": leg.duration_min,
                "distance_km": result.get("distance"),
            })
        for future in pending:
            daily, leg, origin, destination = futures[future]
            report["skipped"] += 1
            report["reasons"].append(f"{origin}->{destination}:timeout")
            future.cancel()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    # 交通耗时回填后重新排时间，避免“前一项结束 + 真实车程”超过下一项开始。
    try:
        from agent.deep_plan import _normalize_day_times
        for daily in getattr(plan, "daily_plans", []) or []:
            _normalize_day_times(daily)
    except Exception:  # noqa: BLE001
        pass

    if report["verified"] and not report["skipped"]:
        report["status"] = "ok"
    elif report["verified"]:
        report["status"] = "partial"
    else:
        report["status"] = "failed"
    return {"plan": plan, "report": report}


__all__ = ["enrich_plan", "clear_cache"]
