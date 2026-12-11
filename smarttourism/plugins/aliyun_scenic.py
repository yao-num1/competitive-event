# -*- coding: utf-8 -*-
"""
阿里云云市场 · 聚美智数「全国景点查询」插件
==========================================
接口（云市场网关）：
  POST https://jmqgjdcx.market.alicloudapi.com/area/scenic-spots
  Authorization: APPCODE <AppCode>
  Content-Type: application/x-www-form-urlencoded
  body: keyword / proId / cityId / areaId / page

注意：该接口只接受 form 表单，JSON body 会返回 400；返回的门票/开放时间可能是
历史渠道数据（样例里有 2015/2014 日期），只能作为「参考」，不能标成实时。

辅助接口：
  POST /area/province  → 省份列表
  POST /area/city      → 城市/区县列表（必须传 proId）
"""

from __future__ import annotations

import re
from typing import Any, Dict, List

import requests

try:
    from . import BasePlugin
    from .quota import QuotaTracker
except ImportError:  # 直接运行时
    from plugins import BasePlugin
    from plugins.quota import QuotaTracker
    from plugins.quota import QuotaTracker


DEFAULT_ENDPOINT = "https://jmqgjdcx.market.alicloudapi.com"
SEARCH_PATH = "/area/scenic-spots"
PROVINCE_PATH = "/area/province"
CITY_PATH = "/area/city"

# 常用目的地 cityId（接口按 cityId 过滤，否则「西湖」会命中全国十几个西湖）
CITY_IDS = {
    "杭州": "383", "北京": "1", "上海": "25", "成都": "104",
    "西安": "233", "厦门": "194", "丽江": "374", "桂林": "203",
    "三亚": "314", "大理": "373", "苏州": "226", "南京": "224",
}


class AliyunScenicPlugin(BasePlugin):
    name = "aliyun_scenic"
    display_name = "🏞️ 阿里云景点查询"
    description = "聚美智数全国景点查询（门票/开放时间参考）"
    version = "1.0.0"
    required_config = ["appcode"]

    def __init__(self, config: dict = None):
        super().__init__(config)
        config = config or {}
        self.appcode = str(config.get("appcode") or "").strip()
        self.endpoint = str(config.get("endpoint") or DEFAULT_ENDPOINT).rstrip("/")
        self.timeout = float(config.get("timeout") or 12)
        self.quota = QuotaTracker("aliyun_scenic", int(config.get("daily_limit") or 100),
                                  config.get("quota_file") or "")

    def is_configured(self) -> bool:
        return bool(self.appcode)

    def health(self) -> dict:
        return {"configured": self.is_configured(), "quota": self.quota.status()}

    def _post(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not self.is_configured():
            return {"status": "not_configured", "message": "请配置 aliyun_scenic_appcode"}
        if not self.quota.consume():
            return {"status": "quota_exhausted", "message": "聚美景点额度已用尽，已自动降级"}
        try:
            resp = requests.post(
                self.endpoint + path,
                headers={"Authorization": f"APPCODE {self.appcode}"},
                data=payload,
                timeout=(5, self.timeout),
            )
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "message": f"请求失败: {exc}"}
        if resp.status_code == 403:
            return {"status": "error", "message": "AppCode 无效或无权限", "error_code": "auth"}
        try:
            data = resp.json()
        except ValueError:
            return {"status": "error", "message": f"非 JSON 响应: {resp.text[:200]}"}
        return {"status": "ok", "http": resp.status_code, "data": data}

    @staticmethod
    def _ticket_prices(item: Dict[str, Any]) -> List[str]:
        prices: List[str] = []
        for group in item.get("priceList") or []:
            for entity in (group or {}).get("entityList") or []:
                amount = str(entity.get("Amount") or "").strip()
                advice = str(entity.get("AmountAdvice") or "").strip()
                name = str(entity.get("TicketName") or "").strip()
                if amount:
                    prices.append(f"{name or '门票'} 约{amount}元" + (
                        f"（渠道价{advice}）" if advice and advice != amount else ""))
                if len(prices) >= 4:
                    return prices
        price = str(item.get("price") or "").strip()
        if price and not prices:
            prices.append(f"参考价 {price} 元")
        return prices[:4]

    def search(self, params: Dict[str, Any]) -> Dict[str, Any]:
        city = str(params.get("city") or "").strip()
        payload = {
            "keyword": str(params.get("keyword") or "").strip(),
            "proId": str(params.get("pro_id") or "").strip(),
            "cityId": str(params.get("city_id") or CITY_IDS.get(city, "")).strip(),
            "areaId": str(params.get("area_id") or "").strip(),
            "page": str(params.get("page") or 1),
        }
        payload = {key: value for key, value in payload.items() if value not in ("", None)}
        result = self._post(SEARCH_PATH, payload)
        if result.get("status") != "ok":
            return result
        data = result.get("data") or {}
        if data.get("code") != 200:
            return {"status": "empty", "message": str(data.get("msg") or "未找到景点"),
                    "code": data.get("code"), "raw": data}
        items = ((data.get("data") or {}).get("list") or [])
        attractions = []
        for item in items:
            if not isinstance(item, dict):
                continue
            attractions.append({
                "name": item.get("name") or "",
                "city": item.get("cityName") or city,
                "address": re.sub(r"\s+", " ", str(item.get("address") or "")).strip(),
                "level": item.get("star") or "",
                "open_time": item.get("opentime") or "",
                "price": item.get("price") or "",
                "tickets": self._ticket_prices(item),
                "summary": str(item.get("summary") or "")[:120],
                "location": item.get("location") or {},
            })
        return {"status": "ok", "source": "aliyun_scenic", "city": city,
                "total": ((data.get("data") or {}).get("allNum")), "attractions": attractions}

    def execute(self, params: dict) -> dict:
        params = params or {}
        action = str(params.get("action") or "search").lower()
        if action in ("provinces", "province"):
            return self._post(PROVINCE_PATH, {})
        if action in ("cities", "city"):
            return self._post(CITY_PATH, {"proId": str(params.get("pro_id") or "")})
        return self.search(params)

    def format_for_llm(self, result: dict) -> str:
        if result.get("status") != "ok":
            return ""
        lines = [f"## 🏞️ 阿里云景点查询（{result.get('city') or '全国'}，来源：聚美智数/云市场，参考）"]
        for item in (result.get("attractions") or [])[:5]:
            detail = [item.get("name")]
            if item.get("level"):
                detail.append(item["level"])
            if item.get("open_time"):
                detail.append(f"开放：{item['open_time']}")
            if item.get("tickets"):
                detail.append("门票：" + "；".join(item["tickets"][:2]))
            if item.get("address"):
                detail.append(item["address"])
            lines.append("- " + " · ".join(str(part) for part in detail if part))
        lines.append("（门票/开放时间可能是历史渠道数据，必须标注「参考」，出行前以官方为准）")
        return "\n".join(lines)
