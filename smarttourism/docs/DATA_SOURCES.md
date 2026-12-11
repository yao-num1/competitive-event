# 数据源生态（FlyAI + 高德 + 聚美/万维）

## 取数优先级

```
酒店：飞猪 FlyAI（展示价 + 预订链接）
门票/景点：飞猪 FlyAI（优先） → 聚美智数（历史参考价兜底）
天气：高德天气
美食：万维易源（城市特色菜）
交通：高德路径规划
地图/POI：高德
```

## 稳定性策略

| 策略 | 说明 |
|---|---|
| 缓存 | 酒店/POI 30 分钟，关键词搜索 10 分钟；命中不启动 Node；持久化到 `data/flyai_cache.json`，重启仍生效 |
| 重试 | CLI 超时/失败自动重试 1 次（间隔 0.4s） |
| 熔断 | 连续 3 次失败后熔断 60s，期间快速失败，避免拖垮请求 |
| 并发保护 | 同时最多 2 个 FlyAI CLI 子进程 |
| 额度 | 按自然日计数到 `data/data_source_usage.json`；剩余 ≤20% 自动降级，耗尽快速失败 |
| 降级 | 门票失败 → 聚美；酒店失败 → unavailable（不编造价格） |
| 可观测 | `/api/health` 的 `data_sources` 返回配置、熔断、缓存、额度、平均延迟；前端右下角有数据源角标 |

## 配置

```json
{
  "flyai_api_key": "sk-...",
  "amap_key": "...",
  "amap_js_key": "...",
  "aliyun_scenic_appcode": "...",
  "aliyun_food_appcode": "...",
  "flyai_daily_limit": 0,
  "aliyun_scenic_daily_limit": 100,
  "aliyun_food_daily_limit": 1
}
```

## 注意

- 飞猪价格是展示价，以下单页为准；目标日期未确认时用示例入住日期。
- 聚美数据是历史渠道参考价，只能标“参考”。
- 美团插件、路由、缓存、配置已全部移除。
- `/api/flyai/price`：单项展示价；`/api/flyai/hot-intro`：飞猪简介/评分（不是用户评价）。
