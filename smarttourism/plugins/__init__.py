"""
SmartTourism 插件系统 - 插件基类与注册中心
所有外部数据插件继承 BasePlugin，通过 PluginRegistry 统一管理
"""

import json
import time
from abc import ABC, abstractmethod
from typing import Dict, List, Optional, Any
from datetime import datetime, timedelta


class BasePlugin(ABC):
    """插件基类，所有数据插件必须继承"""

    # ====== 子类必须定义 ======
    name: str = "base"           # 插件唯一标识
    display_name: str = "基础插件"
    description: str = ""
    version: str = "1.0.0"

    # 触发关键词，用于 LLM 自动识别调用
    trigger_keywords: List[str] = []

    # 需要配置的 API Key（如飞猪、高德等）
    required_config: List[str] = []

    def __init__(self, config: dict = None):
        self.config = config or {}
        self.last_fetch: Dict[str, float] = {}
        self.cache: Dict[str, Any] = {}
        self.cache_ttl: int = 600  # 默认缓存 10 分钟

    def is_configured(self) -> bool:
        """检查插件是否已配置好"""
        return all(k in self.config for k in self.required_config)

    def should_trigger(self, user_query: str) -> float:
        """判断是否应该触发此插件，返回 0-1 的置信度"""
        if not self.trigger_keywords:
            return 0.0
        query_lower = user_query.lower()
        matches = sum(1 for kw in self.trigger_keywords if kw.lower() in query_lower)
        return min(matches / max(len(self.trigger_keywords) * 0.3, 1), 1.0)

    def get_cached_or_fetch(self, cache_key: str, fetch_fn, ttl: int = None):
        """带缓存的通用数据获取"""
        ttl = ttl or self.cache_ttl
        now = time.time()
        if cache_key in self.cache and (now - self.last_fetch.get(cache_key, 0)) < ttl:
            return self.cache[cache_key]
        data = fetch_fn()
        self.cache[cache_key] = data
        self.last_fetch[cache_key] = now
        return data

    @abstractmethod
    def execute(self, params: dict) -> dict:
        """执行插件核心逻辑，返回结构化数据"""
        pass

    def format_for_llm(self, result: dict) -> str:
        """将插件返回数据格式化为 LLM 可理解的文本"""
        return json.dumps(result, ensure_ascii=False, indent=2)


class PluginRegistry:
    """插件注册中心，单例模式"""

    _instance = None
    _plugins: Dict[str, BasePlugin] = {}

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def register(self, plugin: BasePlugin):
        self._plugins[plugin.name] = plugin
        dn = plugin.display_name.encode('ascii', 'ignore').decode('ascii') if plugin.display_name else plugin.name
        print(f"  [Plugin] 注册: {dn} (/{plugin.name})")

    def get(self, name: str) -> Optional[BasePlugin]:
        return self._plugins.get(name)

    def list_all(self) -> List[BasePlugin]:
        return list(self._plugins.values())

    def list_configured(self) -> List[BasePlugin]:
        return [p for p in self._plugins.values() if p.is_configured()]

    def auto_trigger(self, user_query: str) -> List[tuple]:
        """根据用户输入自动匹配应触发的插件，返回 [(plugin, confidence)]"""
        results = []
        for plugin in self._plugins.values():
            if not plugin.is_configured():
                continue
            confidence = plugin.should_trigger(user_query)
            if confidence > 0.2:
                results.append((plugin, confidence))
        results.sort(key=lambda x: x[1], reverse=True)
        return results


registry = PluginRegistry()
