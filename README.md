# 竞赛项目作品集 · Competitive Events

两个参赛项目的源码留档：一个 AI 文旅智能体平台，一个跨境电商大促定价模型。

| 项目 | 类型 | 角色 | 时间 |
|---|---|---|---|
| [智旅灵犀 SmartTourism](smarttourism/) | AI 应用 / Agent 平台 | 团队 4 人，负责插件层与灵感库 | 2026.06 – 2026.10 |
| [SHEIN O3 赢在黑五](shein-o3-blackfriday/) | 运筹优化 / 需求建模 | 团队 4 人，负责定价模型与交付 | 2026.12 |

---

## 智旅灵犀 SmartTourism

面向文旅行业的全场景智能辅助系统，Flask + 国产大模型 API + 高德/美团等 8 个数据插件，覆盖智能问答、行程规划、营销生成、灵感库、文创赋能、客群匹配六个场景，并针对超时、欠费、限流做了四级降级。

**技术栈**：Python / Flask / waitress / SQLite / SSE 流式输出 / 多模型热切换 / 插件注册表 / 抖音热点检索与二次验证 / 火山方舟 Seedream 生图

**本人负责**

- 插件层：7 个数据插件的注册、超时与异常兜底、结果归一化，以及插件配置后台化（`plugins/`）
- 灵感库：抖音热点检索 → 文创可用性二次校验 → 12 小时滚动池（上限 300 条）→ 分类均衡出卡 → 配图懒生成与缓存（`server/social_data.py`）

**运行**

```bash
cd smarttourism
pip install -r requirements.txt
# 复制 .env.example 为 .env 并填入自己的 Key
python server/run_server.py      # 默认 http://127.0.0.1:5050
```

`/api/health` 可查看插件加载、配额与降级状态。

> `submission-2026-10/` 是提交竞赛时的源码快照，仅作留档，依赖与导入未修复，请以根目录版本为准。
> 仓库内已剔除数据库、缓存、日志与所有 API Key（`data/` 不入库）。

---

## SHEIN O3 赢在黑五（黑五商品智能定价）

SHEIN AI 创新挑战赛 Track A 全球智能运营赛道赛题：为 1000 个 SKU 制定黑五七天折扣方案，在 5% 毛利线、七天共享库存与补贴预算约束下最大化计分 GMV。

**方法**：需求拆成「类目总量 × 类目内份额 × 单品弹性」，用两组随机实验分别识别竞争系数 β 与类目总量系数 η；带 SKU/日期固定效应的 Poisson 模型估计价格响应；枚举合法折扣序列后用拉格朗日影子价格二分分配补贴预算，再按边际 GMV 做预算升级。

**结果**（开发批 2000 次蒙特卡洛）：0.8 / 1.0 / 1.2 倍流量得分 +5.844 / +5.871 / +6.245；正式批输出 7000 行，官方 `check_submission.py` 校验 0 格式问题、0 毛利不足。

**运行**

```bash
cd shein-o3-blackfriday/solution
pip install -r requirements.txt
python pricing_model.py --data-dir ../../O3/O3_赢在黑五_资料包/正式盲评包
```

仅依赖 NumPy，确定性输出，重复运行 SHA256 一致。

---

联系方式：yaozihao20052026@163.com