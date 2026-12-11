# -*- coding: utf-8 -*-
"""
阿里云云市场 · 万维易源「ai美食侦探」插件
==========================================
接口：
  GET https://delicious.market.alicloudapi.com/findYourMeal?area=<城市>
  Authorization: APPCODE <AppCode>

返回 showapi_res_body：
  area    城市饮食文化简介
  mealList[{name, description}]  最多 5 道当地美食及推荐理由

只做“城市美食参考”，不提供餐厅地址/价格/营业状态；规划里用于餐饮节点选品。
"""

from __future__ import annotations

import time
from typing import Any, Dict, List

import requests

try:
    from . import BasePlugin
    from .quota import QuotaTracker
except ImportError:  # 直接运行时
    from plugins import BasePlugin
    from plugins.quota import QuotaTracker


DEFAULT_ENDPOINT = "https://delicious.market.alicloudapi.com/findYourMeal"
_CACHE: Dict[str, tuple] = {}
_CACHE_TTL = 24 * 3600


class AliyunFoodPlugin(BasePlugin):
    name = "aliyun_food"
    display_name = "🍜 阿里云美食侦探"
    description = "按城市返回当地特色美食与推荐理由（万维易源）"
    version = "1.0.0"
    required_config = ["appcode"]

    def __init__(self, config: dict = None):
        super().__init__(config)
        config = config or {}
        self.appcode = str(config.get("appcode") or "").strip()
        self.endpoint = str(config.get("endpoint") or DEFAULT_ENDPOINT).strip()
        self.timeout = float(config.get("timeout") or 12)
        self.quota = QuotaTracker("aliyun_food", int(config.get("daily_limit") or 1),
                                  config.get("quota_file") or "")

    def is_configured(self) -> bool:
        return bool(self.appcode)

    def health(self) -> dict:
        return {"configured": self.is_configured(), "quota": self.quota.status()}

    def execute(self, params: dict) -> dict:
        if not self.is_configured():
            return {"status": "not_configured", "message": "请配置 aliyun_food_appcode"}
        params = params or {}
        area = str(params.get("area") or params.get("city") or "").strip()
        if not area:
            return {"status": "error", "message": "缺少 area（城市名）"}
        cached = _CACHE.get(area)
        if cached and time.time() - cached[0] < _CACHE_TTL:
            result = dict(cached[1])
            result["cached"] = True
            return result
        if not self.quota.consume():
            return {"status": "quota_exhausted", "message": "美食额度已用尽，已自动降级"}
        try:
            resp = requests.get(
                self.endpoint,
                headers={"Authorization": f"APPCODE {self.appcode}"},
                params={"area": area},
                timeout=(5, self.timeout),
            )
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "message": f"请求失败: {exc}"}
        if resp.status_code == 403:
            return {"status": "error", "message": "AppCode 无效或无权限", "error_code": "auth"}
        if resp.status_code != 200:
            return {"status": "error", "message": f"HTTP {resp.status_code}: {resp.text[:200]}"}
        try:
            data = resp.json()
        except ValueError:
            return {"status": "error", "message": f"非 JSON 响应: {resp.text[:200]}"}
        body = data.get("showapi_res_body") or {}
        if data.get("showapi_res_code") != 0 or body.get("ret_code") not in (0, None):
            return {"status": "error", "message": str(data.get("showapi_res_error") or "接口返回失败")[:200]}
        meals: List[Dict[str, str]] = []
        for item in body.get("mealList") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            meals.append({"name": name, "description": str(item.get("description") or "").strip()})
        if not meals:
            return {"status": "empty", "message": "未返回美食", "area": area}
        result = {
            "status": "ok", "source": "aliyun_food", "area": area,
            "intro": str(body.get("area") or "").strip(),
            "meals": meals[:5],
        }
        _CACHE[area] = (time.time(), result)
        return result

    def format_for_llm(self, result: dict) -> str:
        if result.get("status") != "ok":
            return ""
        lines = [f"## 🍜 {result.get('area')}当地美食（来源：万维易源/云市场）"]
        if result.get("intro"):
            lines.append(str(result["intro"])[:300])
        for meal in result.get("meals") or []:
            lines.append(f"- **{meal['name']}**：{meal.get('description', '')}")
        lines.append("（用于餐饮节点选品；具体餐厅地址/营业时间/价格需另行核实）")
        return "\n".join(lines)
