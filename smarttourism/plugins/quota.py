# -*- coding: utf-8 -*-
"""数据源额度跟踪：按自然日计数，持久化到 data/data_source_usage.json。

用途：
  - 云市场 API 的套餐额度（聚美 100 次、美食 1 次）接近/耗尽时自动降级；
  - 飞猪额度未知时 daily_limit=0，只统计不限制；
  - /api/health 暴露 remaining/used，前端角标显示黄/红。
"""

from __future__ import annotations

import json
import os
import threading
from datetime import date
from typing import Dict


DEFAULT_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data", "data_source_usage.json",
)


class QuotaTracker:
    def __init__(self, name: str, daily_limit: int = 0, file: str = "",
                 warn_ratio: float = 0.2):
        self.name = name
        try:
            self.daily_limit = max(0, int(daily_limit or 0))
        except (TypeError, ValueError):
            self.daily_limit = 0
        self.file = file or DEFAULT_FILE
        try:
            self.warn_ratio = max(0.0, min(float(warn_ratio), 0.5))
        except (TypeError, ValueError):
            self.warn_ratio = 0.2
        self._lock = threading.RLock()
        self._data: Dict[str, Dict[str, int]] = self._load()

    def _load(self) -> Dict[str, Dict[str, int]]:
        try:
            with open(self.file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return {str(k): {str(n): int(v) for n, v in (day or {}).items()}
                        for k, day in data.items() if isinstance(day, dict)}
        except Exception:  # noqa: BLE001
            pass
        return {}

    def _save(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.file), exist_ok=True)
            tmp = self.file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, self.file)
        except Exception:  # noqa: BLE001
            pass

    def _today(self) -> str:
        return date.today().isoformat()

    def used(self) -> int:
        with self._lock:
            return int((self._data.get(self._today()) or {}).get(self.name, 0))

    def status(self) -> dict:
        with self._lock:
            used = self.used()
            limit = self.daily_limit
            remaining = max(0, limit - used) if limit else None
            exhausted = bool(limit) and used >= limit
            warn_at = max(1, int(limit * self.warn_ratio)) if limit >= 10 else 0
            degraded = bool(limit) and not exhausted and warn_at > 0 and (remaining or 0) <= warn_at
            return {
                "limit": limit, "used": used, "remaining": remaining,
                "exhausted": exhausted, "degraded": degraded,
                "date": self._today(),
            }

    def can_call(self) -> bool:
        return not self.status()["exhausted"]

    def consume(self, n: int = 1) -> bool:
        with self._lock:
            state = self.status()
            # 接近额度上限只做告警，不阻断：否则剩 20 次也会直接停掉，用户当天就查不到票价。
            if state["exhausted"]:
                return False
            today = self._today()
            used = int((self._data.get(today) or {}).get(self.name, 0))
            if self.daily_limit and used + n > self.daily_limit:
                return False
            day = self._data.setdefault(today, {})
            day[self.name] = used + n
            # 只保留最近 14 天，避免文件无限增长
            for old in sorted(self._data.keys())[:-14]:
                self._data.pop(old, None)
            self._save()
            return True


__all__ = ["QuotaTracker", "DEFAULT_FILE"]
