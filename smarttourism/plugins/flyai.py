# -*- coding: utf-8 -*-
"""
飞猪 FlyAI 插件
================
通过官方 CLI `@fly-ai/flyai-cli` 调用飞猪 MCP：
  - search-hotel  酒店（真实展示价 + 预订跳转）
  - search-poi    景点/POI（含门票信息）
  - keyword-search 全品类商品搜索

CLI 走 stdout 单行 JSON；Windows 下 Node 退出时可能打印
`Assertion failed ... uv_handle` 并以 1 退出，但 stdout JSON 是完整的，
因此解析以 JSON 为准，不能只看 returncode。

API Key 可选：配置 flyai_api_key 后通过环境变量 FLYAI_API_KEY 传入。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from typing import Any, Dict, List

from .quota import QuotaTracker

try:
    from . import BasePlugin
except ImportError:  # 直接运行时
    from plugins import BasePlugin


class FlyAIPlugin(BasePlugin):
    name = "flyai"
    display_name = "✈️ 飞猪 FlyAI"
    description = "飞猪酒店/景点门票/全品类搜索（官方 CLI）"
    version = "1.0.0"
    required_config: List[str] = []

    def __init__(self, config: dict = None):
        super().__init__(config)
        config = config or {}
        self.api_key = str(config.get("api_key") or "").strip()
        self.npx = str(config.get("npx") or "").strip() or shutil.which("npx") or "npx"
        self.timeout = float(config.get("timeout") or 30)
        self._lock = threading.RLock()
        self._semaphore = threading.BoundedSemaphore(2)
        self._cache: Dict[str, tuple] = {}
        self._cache_max = 128
        self._cache_file = str(config.get("cache_file") or os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "data", "flyai_cache.json"))
        self._load_cache()
        self._consecutive_failures = 0
        self._circuit_open_until = 0.0
        self.quota = QuotaTracker("flyai", int(config.get("daily_limit") or 0),
                                  config.get("quota_file") or "")
        self._metrics = {
            "calls": 0, "success": 0, "failure": 0, "timeout": 0,
            "cache_hits": 0, "total_ms": 0, "circuit_opens": 0,
        }

    def is_configured(self) -> bool:
        # CLI 无 Key 也能用；有 npx 即可。Key 只影响额度。
        return bool(self.npx)

    def _run_once(self, args: List[str], timeout: float) -> Dict[str, Any]:
        cmd = [self.npx, "-y", "@fly-ai/flyai-cli", *args]
        env = os.environ.copy()
        if self.api_key:
            env["FLYAI_API_KEY"] = self.api_key
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=timeout, env=env,
            )
        except subprocess.TimeoutExpired:
            return {"status": "timeout", "message": f"FlyAI CLI 超时（>{timeout:.0f}s）"}
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "message": f"FlyAI CLI 启动失败: {exc}"}
        stdout = (proc.stdout or "").strip()
        payload = None
        if stdout:
            try:
                payload = json.loads(stdout)
            except json.JSONDecodeError:
                for line in reversed(stdout.splitlines()):
                    line = line.strip()
                    if line.startswith("{"):
                        try:
                            payload = json.loads(line)
                            break
                        except json.JSONDecodeError:
                            continue
        if not isinstance(payload, dict):
            message = (proc.stderr or stdout or "无输出").strip()[-300:]
            return {"status": "error", "message": f"FlyAI 未返回 JSON: {message}"}
        if payload.get("status") not in (0, None):
            return {"status": "error", "message": str(payload.get("message") or "FlyAI 返回失败")[:200]}
        return {"status": "ok", "data": payload.get("data") or payload, "raw": payload}

    def _run(self, args: List[str], timeout: float = 0) -> Dict[str, Any]:
        timeout = timeout or self.timeout
        if not self.quota.consume():
            return {"status": "quota_exhausted", "error_code": "quota_exhausted",
                    "message": "飞猪当日额度已用尽，已自动降级"}
        now = time.time()
        with self._lock:
            if self._circuit_open_until > now:
                return {"status": "error", "error_code": "circuit_open",
                        "message": "FlyAI 连续失败，熔断中，请稍后重试"}
        last = {"status": "error", "message": "FlyAI 未执行"}
        for attempt in range(2):
            started = time.monotonic()
            with self._semaphore:
                last = self._run_once(args, timeout)
            elapsed = round((time.monotonic() - started) * 1000)
            with self._lock:
                self._metrics["calls"] += 1
                self._metrics["total_ms"] += elapsed
                if last.get("status") == "ok":
                    self._metrics["success"] += 1
                    self._consecutive_failures = 0
                    self._circuit_open_until = 0.0
                    return last
                if last.get("status") == "timeout":
                    self._metrics["timeout"] += 1
                else:
                    self._metrics["failure"] += 1
                self._consecutive_failures += 1
                if self._consecutive_failures >= 3:
                    self._circuit_open_until = time.time() + 60
                    self._metrics["circuit_opens"] += 1
            if attempt == 0:
                time.sleep(0.4)
        return last

    def _load_cache(self) -> None:
        try:
            with open(self._cache_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:  # noqa: BLE001
            return
        if not isinstance(data, dict):
            return
        now = time.time()
        with self._lock:
            for key, item in data.items():
                try:
                    ts, ttl, value = item
                    if now - float(ts) <= float(ttl) and isinstance(value, dict):
                        self._cache[str(key)] = (float(ts), int(ttl), value)
                except Exception:  # noqa: BLE001
                    continue

    def _save_cache(self) -> None:
        try:
            os.makedirs(os.path.dirname(self._cache_file), exist_ok=True)
            tmp = self._cache_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._cache, fh, ensure_ascii=False)
            os.replace(tmp, self._cache_file)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _cache_key(action: str, args: List[str]) -> str:
        return action + "|" + "|".join(args)

    def _cache_get(self, key: str) -> Dict[str, Any] | None:
        with self._lock:
            hit = self._cache.get(key)
            if not hit:
                return None
            ts, ttl, value = hit
            if time.time() - ts > ttl:
                self._cache.pop(key, None)
                return None
            self._metrics["cache_hits"] += 1
            result = dict(value)
            result["cached"] = True
            result["cache_age"] = round(time.time() - ts)
            return result

    def _cache_put(self, key: str, value: Dict[str, Any], ttl: int) -> None:
        with self._lock:
            if len(self._cache) >= self._cache_max:
                for old_key in list(self._cache.keys())[: self._cache_max // 2]:
                    self._cache.pop(old_key, None)
            self._cache[key] = (time.time(), ttl, dict(value))
            self._save_cache()

    def health(self) -> Dict[str, Any]:
        with self._lock:
            calls = max(1, self._metrics["calls"])
            return {
                "name": self.name,
                "configured": self.is_configured(),
                "circuit_open": self._circuit_open_until > time.time(),
                "consecutive_failures": self._consecutive_failures,
                "cache_entries": len(self._cache),
                "cache_file": self._cache_file,
                "quota": self.quota.status(),
                "metrics": dict(self._metrics),
                "avg_latency_ms": round(self._metrics["total_ms"] / calls),
            }

    def _cached_run(self, action: str, args: List[str], timeout: float, ttl: int,
                    force_refresh: bool = False) -> Dict[str, Any]:
        key = self._cache_key(action, args)
        if not force_refresh:
            cached = self._cache_get(key)
            if cached is not None:
                return cached
        result = self._run(args, timeout)
        if result.get("status") == "ok":
            self._cache_put(key, result, ttl)
        return result

    def search_hotels(self, params: Dict[str, Any]) -> Dict[str, Any]:
        dest = str(params.get("dest_name") or params.get("city") or "").strip()
        if not dest:
            return {"status": "error", "message": "缺少 dest_name（目的地）"}
        args = ["search-hotel", "--dest-name", dest]
        poi = str(params.get("poi_name") or "").strip()
        if poi:
            args += ["--poi-name", poi]
        key_words = str(params.get("key_words") or "").strip()
        if key_words:
            args += ["--key-words", key_words]
        check_in = str(params.get("check_in") or "").strip()
        check_out = str(params.get("check_out") or "").strip()
        if check_in:
            args += ["--check-in-date", check_in]
        if check_out:
            args += ["--check-out-date", check_out]
        stars = str(params.get("hotel_stars") or "").strip()
        if stars:
            args += ["--hotel-stars", stars]
        max_price = params.get("max_price")
        if max_price not in (None, ""):
            args += ["--max-price", str(max_price)]
        sort = str(params.get("sort") or "").strip()
        if sort:
            args += ["--sort", sort]
        result = self._cached_run("hotel", args, float(params.get("timeout") or 0), 1800,
                                  bool(params.get("force_refresh")))
        if result.get("status") != "ok":
            return result
        data = result.get("data") or {}
        items = data.get("itemList") or []
        hotels = []
        for item in items:
            if not isinstance(item, dict):
                continue
            price = str(item.get("price") or "").replace("¥", "").strip()
            hotels.append({
                "name": item.get("name") or "",
                "price": price,
                "star": item.get("star") or "",
                "rate": item.get("rate") or "",
                "address": item.get("address") or "",
                "booking_url": item.get("detailUrl") or "",
                "latitude": item.get("latitude") or "",
                "longitude": item.get("longitude") or "",
                "image": item.get("mainPic") or "",
            })
        if not hotels:
            return {"status": "empty", "message": "FlyAI 未返回酒店", "raw": data}
        return {"status": "ok", "source": "flyai_hotel", "city": dest, "hotels": hotels[:8],
                "cached": bool(result.get("cached")), "cache_age": result.get("cache_age")}

    def search_poi(self, params: Dict[str, Any]) -> Dict[str, Any]:
        city = str(params.get("city") or params.get("city_name") or "").strip()
        if not city:
            return {"status": "error", "message": "缺少 city"}
        args = ["search-poi", "--city-name", city]
        category = str(params.get("category") or "").strip()
        if category:
            args += ["--category", category]
        result = self._cached_run("poi", args, float(params.get("timeout") or 0), 1800,
                                  bool(params.get("force_refresh")))
        if result.get("status") != "ok":
            return result
        items = ((result.get("data") or {}).get("itemList") or [])
        pois = []
        for item in items:
            if not isinstance(item, dict):
                continue
            ticket = item.get("ticketInfo") or {}
            pois.append({
                "name": item.get("name") or "",
                "address": item.get("address") or "",
                "category": item.get("category") or "",
                "level": item.get("poiLevel") or "",
                "description": item.get("description") or "",
                "ticket_price": ticket.get("price") or "",
                "ticket_name": ticket.get("ticketName") or "",
                "booking_url": item.get("jumpUrl") or "",
                "latitude": item.get("latitude") or "",
                "longitude": item.get("longitude") or "",
                "image": item.get("mainPic") or "",
            })
        if not pois:
            # search-poi 偶发返回空列表时，用 keyword-search 兜底（商品标题/价格/购票链接）。
            fallback = self.keyword_search({"query": f"{city}景点门票",
                                            "timeout": params.get("timeout") or 0})
            for product in fallback.get("products") or []:
                title = str(product.get("title") or "").strip()
                if not title:
                    continue
                pois.append({
                    "name": title, "address": "", "category": "景点", "level": "",
                    "description": "", "ticket_price": product.get("price") or "",
                    "ticket_name": "飞猪商品", "booking_url": product.get("booking_url") or "",
                    "latitude": "", "longitude": "", "image": product.get("image") or "",
                })
        return {"status": "ok", "source": "flyai_poi", "city": city, "pois": pois,
                "cached": bool(result.get("cached")), "cache_age": result.get("cache_age")}

    def keyword_search(self, params: Dict[str, Any]) -> Dict[str, Any]:
        query = str(params.get("query") or "").strip()
        if not query:
            return {"status": "error", "message": "缺少 query"}
        result = self._cached_run("keyword", ["keyword-search", "--query", query],
                                  float(params.get("timeout") or 0), 600,
                                  bool(params.get("force_refresh")))
        if result.get("status") != "ok":
            return result
        items = ((result.get("data") or {}).get("itemList") or [])
        products = []
        for item in items:
            info = item.get("info") if isinstance(item, dict) else None
            if not isinstance(info, dict):
                continue
            products.append({
                "title": info.get("title") or "",
                "price": info.get("price") or "",
                "booking_url": info.get("jumpUrl") or "",
                "image": info.get("picUrl") or "",
            })
        return {"status": "ok", "source": "flyai_search", "query": query, "products": products,
                "cached": bool(result.get("cached")), "cache_age": result.get("cache_age")}

    def execute(self, params: dict) -> dict:
        params = params or {}
        action = str(params.get("action") or "search_hotel").lower()
        if action in ("hotel", "search_hotel", "search-hotel"):
            return self.search_hotels(params)
        if action in ("poi", "search_poi", "search-poi"):
            return self.search_poi(params)
        if action in ("keyword", "search", "keyword-search"):
            return self.keyword_search(params)
        return {"status": "error", "message": f"未知 action: {action}"}

    def format_for_llm(self, result: dict) -> str:
        if result.get("status") != "ok":
            return ""
        if result.get("source") == "flyai_hotel":
            lines = [f"## 🏨 飞猪酒店（{result.get('city')}，展示价）"]
            for hotel in result.get("hotels") or []:
                price = f"¥{hotel['price']}/晚起" if hotel.get("price") else "价格待确认"
                lines.append(f"- **{hotel.get('name')}**（{hotel.get('star') or '酒店'}）"
                             f"{price}；{hotel.get('address', '')}")
                if hotel.get("booking_url"):
                    lines.append(f"  预订：{hotel['booking_url']}")
            lines.append("（价格随日期/房态变化，以下单页为准）")
            return "\n".join(lines)
        if result.get("source") == "flyai_poi":
            lines = [f"## 🎫 飞猪景点/门票（{result.get('city')}）"]
            for poi in (result.get("pois") or [])[:8]:
                price = f"；门票 {poi['ticket_price']} 起" if poi.get("ticket_price") else ""
                lines.append(f"- **{poi.get('name')}**{price}；{poi.get('address', '')}")
                if poi.get("booking_url"):
                    lines.append(f"  购票：{poi['booking_url']}")
            return "\n".join(lines)
        if result.get("source") == "flyai_search":
            lines = [f"## ✈️ 飞猪搜索：{result.get('query')}"]
            for product in (result.get("products") or [])[:8]:
                lines.append(f"- **{product.get('title')}**：{product.get('price') or '价格待确认'}")
                if product.get("booking_url"):
                    lines.append(f"  链接：{product['booking_url']}")
            return "\n".join(lines)
        return ""
