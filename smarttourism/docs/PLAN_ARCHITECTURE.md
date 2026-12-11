# 规划功能架构（2026-11 改版）

> 适用范围：`/api/plan` 及其背后的 LangGraph 规划主图。  
> 目标：把「规则、提示词、校验」收敛成单一事实源，把真实数据变成硬约束，把修改从
> 「全量重生成」变成「确定性 patch」。

---

## 1. 一句话架构

```
Flask 单体（waitress）
  └─ /api/plan
       ├─ 治理层：限流 / 幂等 / 取消 / 结构化落库
       ├─ 确定性修改：PlanPatch（不调模型）
       └─ 生成链路：
            规则骨架 + 实时数据
              → LangGraph 规划主图
                   planner(检查清单) → draft(结构化 ScenePlan)
                   → enrich(高德路径) → validate(规则目录硬校验)
                   → critic(规则 id 级审校) → repair(≤1) → finalize(渲染)
              → SSE：thinking_status / plan_stage / plan_meta / content / [DONE]
```

---

## 2. 模块与职责

| 模块 | 职责 |
|---|---|
| `server/agent/plan_rules.py` | **唯一事实源**：十一章标题、规则目录、错误码→修复建议、开放时间解析、天气推导、新增硬校验 |
| `server/agent/plan_graph.py` | LangGraph 规划主图：条件边、事件回调、取消、checkpointer、检查清单清洗与覆盖度 |
| `server/agent/plan_patch.py` | 结构化修改：改主题/预算/增删改活动/移天/删天/改路线；逐条拒绝；只拦新引入的硬错误 |
| `server/agent/plan_enrich.py` | 高德路径回填交通段（driving/walking/transit），缓存 + 超时预算，失败保持 `estimated` |
| `server/agent/deep_plan.py` | 业务约束与 Pydantic Schema；把规则目录注入 prompt/校验；装配规划图；错误码映射 |
| `server/app.py` | `/api/plan`、`/api/plan/stop`、`/api/ops/plan-stats`；限流/幂等/取消；SSE 阶段事件；结构化落库 |
| `dashboard/index.html` | 结构化 `map_route` 优先、`plan_stage` 进度、降级提示、修改时携带 `previous_plan_json` |

---

## 3. 规则目录：prompt 与校验同源

`plan_rules.PLAN_RULES` 中每条规则包含：

```python
PlanRule(
    id="R-SENIOR",
    title="银发执行措施",
    prompt="老人/银发场景每日给午休时间与地点、连续步行控制、代步方式及可撤项目……",
    fix="按天补午休地点与时间、步行控制、代步方式、可撤项目……",
    error_codes=("senior_rest_plan_missing", "senior_intensity_day_duration", ...),
)
```

- `constraints_prompt("deep" | "legacy")` 渲染成 prompt 片段；
- `validate_executability` / `validate_legacy_executability` 产出错误码；
- `explain_errors(errors)` 把错误码翻译成可执行修复建议，供 repair / critic 使用；
- `test_plan_rules.py` 校验：规则 id 唯一、prompt 覆盖全规则、错误码都有修复建议。

这样避免「prompt 加了规则、校验器没加」或反过来的漂移。

---

## 4. 真实数据进入硬约束

### 4.1 开放时间

`opening.status == verified` 且可解析时，计划时段必须落在开放窗口内：

```
dayN.itemM.opening_outside_verified_window
```

解析不了（「以现场为准」）或 `unknown` 一律跳过——宁可漏报，不误杀。

### 4.2 天气

- 目标日期在 3 天预报窗口内：天气标记（降雨/高温）进入 `weather_flags`，按硬约束校验；
- 目标日期未知或较远：进入 `weather_flags_soft`，只产生可见警告：
  `weather_rain_unaddressed / weather_heat_unaddressed`；
- prompt 同时收到「天气推导约束」，但不会把当前天气冒充目标日期。

### 4.3 交通耗时

`plan_enrich.enrich_plan` 调用 `plugins/travel_cost.py`：

- 只处理 `duration_status != verified` 的相邻活动段；
- 成功 → `verified`，来源「高德路径规划（实时）」，带入打车/公交费用；
- 未配置 Key / 插件异常 / 超时 → 保持原状，报告 `not_configured / failed / partial`；
- 进程内缓存 10 分钟，单次最多 8 段，整体超时预算 6 秒。

### 4.4 容量预检（候选景点 × 天数）

规则要求「同一 POI 全程只出现一次」，因此候选数必须 ≥ 天数，否则必然重复或编造。

```
_prepare_plan_candidates：
  本地知识库候选 → 不足时用高德 POI（keyword=景点）扩充到 min(days*2, 9)
  → 写入 plan_capacity {days, available, free_days, expansion}

_plan_capacity_decision：
  free_days = 0            → 正常生成
  0 < free_days <= 2       → 多出的天确定性改为「城市漫步（自由活动）」
  free_days > 2 或无候选    → 返回 need_capacity_choice（建议改天数/自由日/换城市），不调模型
```

自由日由 `deep_plan.enforce_capacity_free_days` 在结构化结果之后确定性替换：
活动名不含「第 N 天」（避免 legacy 校验器把它当成新的一天），
门票/开放时间等写「不适用」，地图路线按真实景点重建。
**任何情况下都不再生成「第 N 天核心景点（待确认）」占位符。**

高德对无法识别的城市会静默回退到默认城市（实测会返回北京景点），因此扩充候选时
要求城市名出现在结果名称/地址里（本地库已收录的城市除外），避免异地景点混入。

安全核验版（兜底）也同步升级：

- 用 `candidate_details` 里本地知识库的票价，标注「来源：本地知识库，参考」；
- 交通从「单日单点，无跨点移动」改为「酒店 → 景点，建议方式，耗时暂未核实」；
- 每天补午餐行；
- 第 7 天这类无候选的天改为自由活动；
- 警告移到编号章节「三、安全核验版说明」，前端浏览层直接可见，不再藏进折叠层。

---

## 5. LangGraph 用法

```
START → planner → draft → enrich → validate ──(硬错误 & 可回炉)──→ repair
             ▲                        │                          │
             └────────────────────────┴──(无硬错误)──→ critic ───┘
                                                          │
                                            (通过/超限/解析失败) → finalize → END
```

- **planner**：产出 `PlanChecklist`（规则 id + 要求 + 关键词），失败自动回退
  「规则目录 + 骨架主题」的确定性清单；
- **draft**：`generate_structured(ScenePlan, mode="tool")`，Schema 作为 function 参数；
- **enrich**：确定性数据增强，不调模型；
- **validate**：规则目录硬校验（含开放时间/场景冲突），有错误直接回炉，不让模型猜；
- **critic**：结构化审校，`failed_checks` 使用规则 id；解析失败按未通过处理；
- **repair**：把错误码翻译成可执行反馈，最多回炉 `max_revisions`（默认 1）；
- **finalize**：渲染十一章，汇总 passed / failure_reason / 回炉次数 / 节点耗时 / 覆盖率。

### 事件

每个节点通过 `on_event(node, payload)` 上报，`/api/plan` 转成 SSE：

```json
{"type":"plan_stage","data":{"stage":"critic","message":"正在独立审校","plan_id":"..."}}
```

### checkpointer

`SMARTTOURISM_PLAN_CHECKPOINT=1` 时启用进程级 MemorySaver：

- `thread_id = plan_id`，可按 plan_id 查看状态；
- `prune_plan_checkpoints` 按线程数上限淘汰，避免内存无界增长；
- 默认关闭：状态保留量取决于部署规模，需按实际流量开启。

### 大计划的拆分生成（7 天稳定走深链路）

一次 tool_call 输出「10 章正文 + 7 天逐日 + 交通段」很容易超过 8192 输出上限，表现为
`executor_structured_output`。现在 draft 节点拆成：

```
逐日计划第 1-4 天（DailyPlanBatch）
逐日计划第 5-N 天（DailyPlanBatch，提示前批已用景点）
十章正文（PlanSections，第 3/4 章由逐日计划确定性覆盖）
→ 合并 ScenePlan → 跨批去重 → 均衡自由日 → 时间槽重排 → 地图路线 → 校验
```

- 跨批去重：重复 POI 用未使用候选替换；
- 均衡自由日：景点被前段用完后，从 2 活动日匀一个到空日；
- 时间槽重排：固定 09:00/12:30/15:00 等槽位，避免模型时间冲突；
- 午餐节点：每天补一个「午餐与周边漫步」非 POI 项，避免下午空白；
- critic 策略：硬校验通过时，审校失败只记 `critic_advisory`，不再回退 legacy；
  无回炉预算（max_revisions=0）时仍严格阻断。


### 检查清单覆盖度

`checklist_coverage` 用关键词做确定性覆盖检查，结果进 `plan_meta`。
未覆盖只作可见指标，不阻断发布（避免关键词误伤）。

---

## 6. 接口变化

### `POST /api/plan`

新增请求字段：

| 字段 | 说明 |
|---|---|
| `plan_id` | 复用/覆盖某次计划（修改时建议传） |
| `previous_plan_json` | 结构化修改的原计划（patch 必需其一） |
| `patch` / `ops` | 结构化操作数组，存在时走确定性修改，不调模型 |
| `idempotency_key` | 显式幂等键，120 秒内相同键复用结果 |

新增响应字段：

| 字段 | 说明 |
|---|---|
| `plan` | 结构化 `ScenePlan`（逐日、交通、地图路线） |
| `plan_id` / `itinerary_id` | 计划标识；成功时已写入 `itineraries` |
| `rules_version` | 规则目录版本 |
| `node_timings` | 规划图各节点耗时 |
| `checklist_coverage` | 检查清单覆盖情况 |
| `route_verification` | 高德路径回填统计 |
| `weather_flags` | 本次生效的天气约束 |
| `capacity` / `need_capacity_choice` | 候选不足时的容量信息与「先让用户选」标记 |
| `idempotent_replay` | 本次是否为幂等复用 |

行为变化：

- 超过限流返回 `429` + `Retry-After`，不再排队等 150 秒超时；
- 深度失败/超时会取消规划图，再回退 legacy；
- 深度成功时自动落库（`plan-archive` 会话兜底）。

### `POST /api/plan/stop`

```json
{"plan_id": "..."}
```

置位取消事件；未命中返回 `found: false`（可能已自然结束）。

### `GET /api/ops/plan-stats`

仅本机/管理员：深度链路运行态、限流配置、在飞计划数、幂等缓存大小、checkpointer 开关。

### patch 操作

| op | 字段 |
|---|---|
| `set_theme` | `day`, `theme` |
| `set_support` | `day`, `text` |
| `set_budget` | `day`, `cost_min`, `cost_max`, `cost_note` |
| `set_budget_tier` | `tier`（经济/中等/豪华…） |
| `add_item` / `replace_item` | `day`, `item`, `index`(可选) |
| `remove_item` / `move_item` | `day`, `index`, `to_day` |
| `set_map_route` | `points` |
| `delete_day` | `day`（自动重编号并同步天数） |

修改后自动：

- 重建缺失交通段（标 `unknown`）；
- 修补地图路线（保留仍存在的点，不足 2 个按行程顺序补齐）；
- 只拒绝「本次修改新引入的硬错误」，原方案已有的待核实项不阻断修改。

前端快路径：修改意见命中「经济/省钱/降低预算」「豪华/升档」「舒适/中等」等预算意图时，
直接调 `set_budget_tier`（几秒返回，其余安排不变）；其它语义修改仍走 LLM 重新规划。

---

## 7. 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `SMARTTOURISM_PLAN_RATE_LIMIT` | 30 | 每 uid/IP 窗口内生成次数上限，0 关闭 |
| `SMARTTOURISM_PLAN_RATE_WINDOW` | 60 | 限流窗口（秒） |
| `SMARTTOURISM_PLAN_CHECKPOINT` | 0 | 是否启用规划图 checkpointer |
| `SMARTTOURISM_PLAN_CHECKPOINT_MAX` | 200 | checkpointer 保留线程数上限 |
| `SMARTTOURISM_PLAN_ROUTER` | 0 | planner/critic 是否按 `model_router` 选便宜模型 |
| `SMARTTOURISM_DEEP_PLAN_TIMEOUT` | 150 | 深度链路超时（秒） |
| `SMARTTOURISM_DEEP_PLAN_WORKERS` | 2 | 深度链路线程池 |

---

## 8. 降级与可观测

```
deep（规划图） ──超时/异常/空──→ legacy（单模型 + 硬校验 + 一次修复）
                                    └──仍失败──→ 安全核验版（诚实模板）
```

- `plan_meta` 明确区分 `route_mode / deep_attempted / deep_succeeded / fallback_reason`；
- HTTP 200 不等于深度成功，前端会提示「本次走的是简化链路」；
- `node_timings` 与 `checklist_coverage` 进入响应，便于定位是「生成慢」还是「校验严」；
- 失败原因码：`deep_timeout / empty_plan / constraint_validation / critic_rejected /
  critic_output_invalid / plan_cancelled / executor_structured_output`。

---

## 9. 测试

```bash
python run_tests.py plan          # 规划相关
python server/agent/test_plan_rules.py
python server/agent/test_plan_graph.py
python server/agent/test_plan_patch.py
python server/agent/test_plan_enrich.py
python server/test_plan_api_v2.py
python server/test_deep_plan.py
```

---

## 10. 明确没做的事

- **不把 `/api/chat` 接进 LangGraph**：对话需要注入插件/RAG/记忆上下文，接图会多 2-3 次
  模型调用且改变既有注入顺序；规划图才是收益明确的地方。
- **不给规划加 RAG**：规划缺的是实时票价/开放时间/路径，不是知识库语义检索。
- **不做微服务/消息队列**：当前量级下「有界线程池 + 快速失败 + 幂等」更划算。
- **`graph.py` 仍保留未接线**：它是通用 ReAct 图的实现与测试载体，接入对话需单独评估成本。

---

## 11. 输出质量优化（2026-11-27）

- 门票/开放/酒店事实先结构化为 	icket_facts / hotel_options / food_meals，再注入逐日生成与正文生成；
- 逐日餐饮节点使用当地具体菜名，不再输出「午餐与周边漫步」占位；模型自带的泛化餐饮名会被确定性替换；
- 门票事实支持名称模糊匹配（如「灵隐寺+飞来峰」命中「灵隐飞来峰」）；
- 校验器新增 dining_generic / dining_duplicate / ticket_fact_unused 质量告警；
- 正文与逐日 prompt 明确要求：餐饮写具体菜名、有事实表时不得写成暂未核实。

---

## 12. 预算一致性与交通回填（2026-11-27）

- 预算解析支持 	otal_budget / 人均×人数 / 总预算文本，逐日费用合计超过上限直接 udget_exceeds；
- 90% 阈值触发 udget_near_limit 警告，executability.budget 返回 limit/per_person/total/within/remaining；
- 交通回填上限提升到 30 段、超时 20s；公交/地铁失败回退驾车估算，并明确改写来源；
- 地名清洗（括注、午餐/酒店前缀）+ 高德 POI 关键字兜底，解决餐饮商户无法地理编码的问题；
- 地理编码结果进程内缓存 24h，避免重复请求拖长规划。

---

## 13. 并行策略（2026-11-27）

- 数据源并行：天气之外的飞猪门票/酒店/万维美食并行拉取；门票内部仍飞猪→聚美串行兜底；
- 逐日批次并行：`SMARTTOURISM_PLAN_BATCH_CONCURRENCY` 控制，默认 `1`；设为 `2` 可并行 1-4/5-7 天批次；
- 实测：模型服务并发会排队，2 路并行时 draft 反而更慢，且合并后易出现 map/leg 不一致；因此默认关闭，保留为实验开关；
- 并行批次按天数比例切分候选，合并后按归一化 POI key 去重，并做最终 map_route/transport_legs 一致性收敛；
- 时间重排会尊重已回填的交通耗时，避免“前一项结束+车程”超过下一项开始。

---

## 14. 质量优先闭环（2026-11-27）

- critic 不再只是 advisory：硬校验通过后，critic 不通过且还有质量修复预算时，进入 repair；质量修复独立计数，只允许 1 次；
- critic 上下文增加 ticket_facts / hotel_options / budget / enrich 报告，避免只看正文做泛泛判断；
- 质量修复后再失败才进入 `critic_advisory`，不会无限重写；
- validate 增加正文泛化短语检查（sectionN.generic_phrase）；
- 逐日批次并行默认关闭（`SMARTTOURISM_PLAN_BATCH_CONCURRENCY=1`），因为当前模型服务并发会排队且合并一致性成本高；
- 数据源并行保留：门票/酒店/美食同时拉取，门票内部仍飞猪→聚美兜底。

---

## 15. 定向修复与安全回退（2026-11-27）

- critic / validate 的失败码会被解析成 `repair_scope.days` / `repair_scope.sections`；
- draft 只重写受影响天，其余天保留；正文因摘要可能变化而整体重生成一次；
- 质量修复独立计数，只允许一次；
- 修复后的计划若硬校验失败，finalize 回退到最近一次硬校验通过的计划，并标记 `repair_reverted`，不再退回 legacy 模板；
- 同一 POI 的括号/后缀变体（如「宋城」与「宋城千古情演出」）按包含关系去重。

---

## 16. 交付质量可见化（2026-11-27）

- 规划页新增「质量信息条」：校验状态、链路类型、预算使用/剩余、质量告警数、数据源可用数；
- 修复回退时显示「修复失败已回退有效计划」，审校未完全通过时显示「审校建议待优化」；
- 点击质量告警可展开具体失败码；
- validate 新增第 8 章预算数值校验：
  - `section8.budget_exceeds`：正文合计超过预算上限；
  - `section8.budget_mismatch`：正文合计与逐日费用偏差超过 35%；
  - `section8.per_person_mismatch`：正文人均与请求人均不一致。

---

## 17. 质量元数据与结构化修复范围（2026-11-27）

- critic 结构化输出新增 `repair_days` / `repair_sections`；repair 节点将其与失败码提取结果合并；
- 前端 `/api/plan` 顶层新增 `repair_reverted / critic_passed / critic_advisory / failure_reason`；
- 规划页质量面板据此显示：校验状态、链路、预算、告警、数据源、修复回退/审校建议；
- 第 8 章预算解析支持「万元」并做全程合计、人均两层校验。

---

## 18. critic 事实对齐（2026-11-27）

- critic prompt 增加 `enrich_report`（交通回填 attempted/verified/skipped/mode/reasons），避免把代码回填的 verified 误判为编造；
- 明确要求 critic 不得把 enrich_report 中已核实的交通段判为「未调用路径规划」；
- repair_scope 支持 critic 结构化 `repair_days/repair_sections`，并解析 `day3`、`d3`、`第3天`、`section8` 等失败码；
- 结构化 scope 与失败码 scope 取并集，避免只依赖一种来源。

---

## 19. 结构化时间链（2026-11-27）

- `validate_executability` 新增 `time_chain`：逐日列出活动 start/end、交通 duration/status、活动间空隙；
- 代码直接标记 `insufficient_transfer`（空隙 < 车程）和 `long_gap`（空隙 ≥ 180 分钟），不靠模型从正文推算；
- critic prompt 注入同一份时间链，并明确要求以 time_chain 为准，减少“凭正文幻觉出时间重叠”；
- 质量修复仍只处理一次，失败回退最近有效计划。

---

## 20. 修复候选准入（2026-11-27）

- 定向修复生成候选后，先按 `_budget_context` 校验总费用；超预算直接 `RepairRejected`；
- 拒绝时保留原有效计划，不整份重写、不退回 legacy，只标记 `repair_reverted`；
- 只有预算等前置准入通过的候选才进入 enrich/validate；
- 这避免了“为了修一个餐饮名，生成一个超预算计划，再整条链路回退”的浪费。

---

## 21. critic 输出损坏的降级策略（2026-11-27）

- 硬校验通过、正文可渲染时，critic JSON 解析失败不再回退 legacy；
- 计划保留，`critic_advisory=true`，`critic_passed=false`；
- 只有硬校验错误、空正文或 `max_revisions=0` 的严格模式才阻断；
- 原因：一次审校 JSON 损坏不应丢掉一份结构完整、预算/交通已校验的计划。

---

## 22. 修复候选评分与拒绝原因（2026-11-27）

- 定向修复候选除预算外，还比较目标天的：重复 POI、泛化餐饮、换乘不足、时间倒置；
- 任一指标比原计划更差即 `RepairRejected`，保留原计划；
- 拒绝原因写入 `report.generation.daily.rejected`，再由 `/api/plan` 顶层 `repair_reason` 返回；
- 规划页质量条显示「修复拒绝：budget:2580/2400」这类具体原因。

---

## 23. 住宿预算透明化（2026-11-27）

- `budget` 报告新增 `lodging`：按飞猪酒店展示价 × 房间数 × 住宿晚数估算；
- 房间数按人数 `ceil(people/2)`，晚数按 `days-1`；
- 新增 `grand_total_min/max`，但不直接把住宿塞进硬错误，避免与逐日费用口径重复；
- 逐日费用未超预算、但含住宿预估超限时，给 `budget_lodging_over_limit` 警告；
- 规划页质量条显示「含住宿预估 X 元」，超出预算时用警告色。

---

## 24. 预算口径与总览覆盖（2026-11-27）

- 前端新增「预算含住宿」开关，请求字段 `budget_include_lodging`；
- 含住宿时使用 `grand_total_max` 做硬校验，超限返回 `budget_exceeds_lodging`；
- 不含住宿时只对逐日费用硬校验，住宿超限给 `budget_lodging_over_limit` 警告；
- `budget.within/remaining` 使用 `effective_total_max`，避免 UI 与校验口径分裂；
- `section3.dayN_missing` 检查总览是否覆盖每天，仅在总览已使用“第N天”结构时启用；
- `ticket_fact_unused` 改为按归一化 POI key 模糊匹配，减少名称变体误报。

---

## 25. 计划输出确定性修复（2026-11-27）

- 每日费用串用检测：当天 `cost_note` 出现其它天 POI/餐饮名称时记 `cost_cross_day` 警告；
- 第 8 章预算若低于「逐日费用 + 住宿估算」的 90%，记 `budget_lodging_mismatch`；
- 演出/夜游偏好下，宋城类节点自动移到最后，18:00 后开始并留 210 分钟；
- 最后一天若主题仍是「抵达/初探」，自动改为「返程与收尾」；
- 午餐时长统一压到 90 分钟内；
- 正文清理「唯一/最顶级/第一选择/绝对」等绝对化表述；
- Deep 与 Legacy prompt 均增加：当日费用只列当天项目、夜场 18:00 后 3-4 小时、返程主题、午餐 90 分钟、禁用绝对化表述。

- 2026-11-27 追加：每日费用跨日串用改为硬错误；夜场、返程主题、午餐时长、住宿预算对账、绝对化表述清理已进入生成后处理。
