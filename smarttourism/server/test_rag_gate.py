# -*- coding: utf-8 -*-
"""
RAG 来源门控测试：不相关的条目不许当"参考来源"
====================================================
背景：
  截图里问"杭州有什么好吃的/住哪"，出处却混进"杭州交通""JW万豪"，
  因为检索只做了 top-k，没有按城市与意图过滤；同时内置示例数据被标成
  "本地知识库"，让用户以为是自己导入的资料。

规则：
  1. 内置示例库按「城市 + 类型」过滤：问吃只出餐饮，问住只出酒店，问交通只出交通；
  2. 行程类跨类型，但按 景点 > 餐饮 > 酒店 > 交通 排序，不让某类占满；
  3. 既没城市也没类型意图 → 返回空（宁可没有出处，也不硬凑）；
  4. 非内置文档（导入资料/自定义）原样保留，不做类型过滤。

不启动服务、不调模型、不读写数据库。

运行：  python server/test_rag_gate.py
"""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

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

import anti_hallucination as AH  # noqa: E402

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


def doc(name, city, typ, score=0.3, builtin=True):
    return SimpleNamespace(
        text=f"{city} {name} {typ}",
        score=score,
        metadata={"name": name, "city": city, "type": typ,
                  "source": "内置示例库" if builtin else "已导入资料",
                  "builtin": builtin},
    )


def names(docs):
    return [str((d.metadata or {}).get("name") or "") for d in docs]


def test_intent_filter():
    print("\n-- 按意图过滤 --")
    docs = [
        doc("杭州交通", "杭州", "transport", 0.29),
        doc("杭州JW万豪酒店", "杭州", "hotel", 0.28),
        doc("外婆家", "杭州", "food", 0.27),
        doc("灵隐寺", "杭州", "scenic", 0.26),
    ]
    food = AH._gate_rag_docs("杭州有什么好吃的", docs)
    check("问吃 → 只留餐饮", names(food) == ["外婆家"], names(food))

    hotel = AH._gate_rag_docs("杭州酒店推荐", docs)
    check("问住 → 只留酒店", names(hotel) == ["杭州JW万豪酒店"], names(hotel))

    transport = AH._gate_rag_docs("杭州交通方便吗", docs)
    check("问交通 → 只留交通", names(transport) == ["杭州交通"], names(transport))

    scenic = AH._gate_rag_docs("杭州有什么好玩的", docs)
    check("问玩 → 只留景点", names(scenic) == ["灵隐寺"], names(scenic))


def test_city_filter():
    print("\n-- 按城市过滤 --")
    docs = [
        doc("三亚南山", "三亚", "scenic", 0.3),
        doc("杭州灵隐寺", "杭州", "scenic", 0.28),
    ]
    got = AH._gate_rag_docs("杭州有什么好玩的", docs)
    check("问杭州 → 不出三亚", names(got) == ["杭州灵隐寺"], names(got))

    got = AH._gate_rag_docs("厦门有什么好玩的", docs)
    check("问厦门（库里没有）→ 空", got == [], names(got))


def test_itinerary_order():
    print("\n-- 行程类跨类型 --")
    docs = [
        doc("楼外楼", "杭州", "food", 0.32),
        doc("杭州交通", "杭州", "transport", 0.22),
        doc("灵隐寺", "杭州", "scenic", 0.21),
        doc("JW万豪", "杭州", "hotel", 0.20),
    ]
    got = AH._gate_rag_docs("杭州3天行程", docs)
    check("行程 → 景点排第一", names(got)[0] == "灵隐寺", names(got))
    check("行程 → 四类各一条", set(names(got)) == {"灵隐寺", "楼外楼", "JW万豪", "杭州交通"}, names(got))
    check("行程 → 顺序 景/餐/住/交",
          names(got) == ["灵隐寺", "楼外楼", "JW万豪", "杭州交通"], names(got))


def test_no_hint():
    print("\n-- 没有城市也没有类型 --")
    docs = [doc("外婆家", "杭州", "food"), doc("灵隐寺", "杭州", "scenic")]
    check("寒暄/泛问 → 空（不硬凑出处）", AH._gate_rag_docs("你好", docs) == [])
    check("泛推荐 → 空（不硬凑出处）", AH._gate_rag_docs("推荐几个小众地方", docs) == [])
    check("空文档 → 空", AH._gate_rag_docs("杭州酒店", []) == [])


def test_non_builtin_passthrough():
    print("\n-- 导入资料不过滤 --")
    docs = [
        doc("用户导入的杭州酒店笔记", "杭州", "hotel", 0.2, builtin=False),
        doc("用户导入的三亚游记", "三亚", "scenic", 0.2, builtin=False),
    ]
    got = AH._gate_rag_docs("杭州酒店", docs)
    check("非内置文档原样保留", len(got) == 2, names(got))


def test_trace():
    print("\n-- 检索轨迹 --")
    docs = [
        doc("杭州交通", "杭州", "transport", 0.29),
        doc("外婆家", "杭州", "food", 0.27),
        doc("灵隐寺", "杭州", "scenic", 0.26),
    ]
    trace = {}
    got = AH._gate_rag_docs("杭州有什么好吃的", docs, trace)
    check("轨迹城市=杭州", trace.get("city") == "杭州", trace)
    check("轨迹类型含 food", "food" in (trace.get("types") or []), trace)
    check("轨迹 gate=filtered", trace.get("gate") == "filtered", trace)

    trace = {}
    AH._gate_rag_docs("厦门有什么好玩的", [doc("杭州灵隐寺", "杭州", "scenic")], trace)
    check("库外城市 gate=unknown_city", trace.get("gate") == "unknown_city", trace)

    trace = {}
    AH._gate_rag_docs("你好", docs, trace)
    check("寒暄 gate=no_signal", trace.get("gate") == "no_signal", trace)

    trace = {}
    AH._gate_rag_docs("杭州酒店", [], trace)
    check("无召回 gate=no_result", trace.get("gate") == "no_result", trace)

    trace = {}
    AH._gate_rag_docs("杭州酒店", [doc("导入酒店", "杭州", "hotel", builtin=False)], trace)
    check("纯导入资料 gate=external", trace.get("gate") == "external", trace)


def main():
    print("=" * 56)
    print("RAG 来源门控测试")
    print("=" * 56)
    test_intent_filter()
    test_city_filter()
    test_itinerary_order()
    test_no_hint()
    test_non_builtin_passthrough()
    test_trace()
    print(f"\n{'=' * 56}\nRAG 门控: {_PASS} passed / {_FAIL} failed\n{'=' * 56}")
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
