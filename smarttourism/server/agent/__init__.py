"""
SmartTourism · Agent 增强层
============================
在现有 ReAct 引擎之上，逐步叠加生产级 Agent 能力：

  tools.py    —— Tool / Function-Calling 抽象层（地基，其余模块都依赖它）
  graph.py    —— LangGraph StateGraph 编排（待建）
  ...

设计原则：依赖注入、可独立导入、可 mock 测试，不破坏现有 app.py / agent_engine.py。
"""
