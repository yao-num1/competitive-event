# -*- coding: utf-8 -*-
"""
对话 Action 卡规则测试：一句话 → 下一步入口
==================================================
卡片只是"建议"，但**错一张会误导用户去一个填错的表单**，所以规则要钉住：
  - 行程：城市/天数/人群/节奏都要抓对，且行程优先于营销；
  - 营销：目的地 + 渠道（小红书/抖音/公众号）要进 prefill；
  - 文创：type=product；
  - 识别不到（寒暄、纯酒店推荐、无城市）就**不返回**，宁可不给。

不启动服务、不调模型、不请求第三方；用 data/ 下的临时库避免污染主库。

运行：  python server/test_chat_action.py
"""

from __future__ import annotations

import os
import sys

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
for p in (_HERE, _ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

# 临时库放 data/ 下：部分环境的系统临时目录不可写，SQLite 会直接打不开
_TEST_DB = os.path.join(_ROOT, "data", "_test_chat_action.db")
os.environ["SMARTTOURISM_DB"] = _TEST_DB
os.environ.setdefault("SMARTTOURISM_MEMORY", "0")
os.environ.setdefault("SMARTTOURISM_LLM_CACHE", "0")

import app as A  # noqa: E402

_PASS = 0
_FAIL = 0


def check(name, cond, extra=""):
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  [PASS] {name}")
    else:
        _FAIL += 1
        print(f"  [FAIL] {name}" + (f"  ({extra})" if extra else ""))


def _prefill(r):
    return (r or {}).get("prefill") or {}


def test_plan_cases():
    print("\n-- 行程类 --")
    r = A.detect_chat_action("带爸妈去杭州玩三天，别太累")
    p = _prefill(r)
    check("带爸妈去杭州玩三天 → plan", (r or {}).get("type") == "plan", r)
    check("城市=杭州", p.get("city") == "杭州", p)
    check("天数=3", p.get("days") == "3", p)
    check("人群=senior", p.get("relationship") == "senior", p)
    check("节奏=slow", p.get("pace") == "slow", p)
    check("hint 含「银发」与「慢节奏」", "银发" in (r or {}).get("hint", "") and "慢节奏" in (r or {}).get("hint", ""), (r or {}).get("hint"))
    check("action 带原始指令（供对话内改行程）", "杭州" in (r or {}).get("instruction", ""), r)

    r = A.detect_chat_action("杭州3天亲子行程")
    p = _prefill(r)
    check("杭州3天亲子行程 → plan", (r or {}).get("type") == "plan", r)
    check("人群=family", p.get("relationship") == "family", p)
    check("兴趣含 family", "family" in (p.get("tags") or []), p)

    r = A.detect_chat_action("一家三口去成都玩四天")
    p = _prefill(r)
    check("一家三口/成都/四天 → plan", (r or {}).get("type") == "plan", r)
    check("城市=成都", p.get("city") == "成都", p)
    check("天数=4", p.get("days") == "4", p)
    check("人群=family", p.get("relationship") == "family", p)

    r = A.detect_chat_action("我想去西安玩两天")
    check("西安/两天 → plan", (r or {}).get("type") == "plan", r)
    check("天数=2", _prefill(r).get("days") == "2", _prefill(r))

    r = A.detect_chat_action("杭州西湖怎么玩")
    check("怎么玩/无天数 → plan（缺省天数不下发）", (r or {}).get("type") == "plan", r)
    check("无天数时 prefill 不含 days", "days" not in _prefill(r), _prefill(r))


def test_marketing_cases():
    print("\n-- 营销类 --")
    r = A.detect_chat_action("帮这家民宿写条小红书文案", "莫干山")
    p = _prefill(r)
    check("民宿/小红书 → marketing", (r or {}).get("type") == "marketing", r)
    check("目的地=莫干山", p.get("destination") == "莫干山", p)
    check("渠道=小红书", p.get("channels") == "小红书", p)

    r = A.detect_chat_action("给杭州西湖写公众号推文")
    p = _prefill(r)
    check("公众号 → article", p.get("type") == "article", p)
    check("渠道=公众号", p.get("channels") == "公众号", p)

    r = A.detect_chat_action("杭州的抖音推广脚本怎么写")
    p = _prefill(r)
    check("抖音 → 渠道=抖音", p.get("channels") == "抖音", p)
    check("渠道与 type 不冲突", p.get("type") == "social", p)

    r = A.detect_chat_action("给杭州西湖做一个七夕活动策划")
    check("活动策划 → marketing", (r or {}).get("type") == "marketing", r)
    check("活动策划目的地=杭州", _prefill(r).get("destination") == "杭州", _prefill(r))


def test_creative_cases():
    print("\n-- 文创类 --")
    r = A.detect_chat_action("杭州有什么文创伴手礼")
    p = _prefill(r)
    check("文创 → creative", (r or {}).get("type") == "creative", r)
    check("type=product", p.get("type") == "product", p)
    check("目的地=杭州", p.get("destination") == "杭州", p)


def test_mode_and_context():
    print("\n-- 模式与共享上下文 --")
    merchant = A.build_system_prompt(mode="merchant")
    tourist = A.build_system_prompt(mode="tourist")
    check("商家模式进入系统提示词", "商家模式" in merchant, merchant[-300:])
    check("游客模式进入系统提示词", "游客模式" in tourist, tourist[-300:])
    check("两种模式提示词不同", merchant != tourist)

    block = A._format_trip_context({
        "city": "杭州", "days": "3", "people": 4, "relationship": "family",
        "budget_amount": 2000, "tags": ["culture", "food"]
    })
    check("上下文含城市", "杭州" in block, block)
    check("上下文含人数", "4人" in block, block)
    check("上下文含人群", "亲子" in block, block)
    check("上下文含预算", "2000元/人" in block, block)
    check("上下文含兴趣中文标签", "人文历史" in block and "美食探店" in block, block)
    check("空上下文返回空", A._format_trip_context({}) == "", A._format_trip_context({}))
    check("非字典上下文返回空", A._format_trip_context("x") == "", A._format_trip_context("x"))


def test_ops_cases():
    print("\n-- 热点类 --")
    r = A.detect_chat_action("最近什么文旅内容容易火")
    check("热点选题 → ops", (r or {}).get("type") == "ops", r)
    check("目标页=home", (r or {}).get("target") == "home", r)

    r = A.detect_chat_action("杭州最近有什么爆款选题")
    check("带城市的热点 → ops 而不是 plan", (r or {}).get("type") == "ops", r)


def test_negative_cases():
    print("\n-- 不应出卡 --")
    for text, dest in [
        ("你好", ""),
        ("推荐杭州酒店", ""),
        ("三天两晚怎么安排", ""),
        ("我明天去西安", ""),
        ("", ""),
    ]:
        r = A.detect_chat_action(text, dest)
        check(f"「{text or '(空)'}」→ None", r is None, r)


def test_priority():
    print("\n-- 优先级 --")
    # 同一句里既有行程词又有营销词：行程优先
    r = A.detect_chat_action("杭州三天行程，顺便写条小红书文案")
    check("行程优先于营销", (r or {}).get("type") == "plan", r)


def main():
    print("=" * 56)
    print("对话 Action 卡规则测试")
    print("=" * 56)
    try:
        test_plan_cases()
        test_marketing_cases()
        test_creative_cases()
        test_ops_cases()
        test_mode_and_context()
        test_negative_cases()
        test_priority()
    finally:
        for suffix in ("", "-wal", "-shm"):
            path = _TEST_DB + suffix
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError:
                pass
    print(f"\n{'=' * 56}\nAction 卡规则: {_PASS} passed / {_FAIL} failed\n{'=' * 56}")
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
