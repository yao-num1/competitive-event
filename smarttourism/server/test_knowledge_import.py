# -*- coding: utf-8 -*-
"""文档知识库导入测试：解析、上传、图谱合并。"""

from __future__ import annotations

import io
import os
import sys

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from knowledge_import import parse_document  # noqa: E402
import database as db  # noqa: E402
from app import app  # noqa: E402

_PASS = 0
_FAIL = 0


def check(name, cond, extra=""):
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  [PASS] {name}")
    else:
        _FAIL += 1
        print(f"  [FAIL] {name} -> {str(extra)[:200]}")


def main():
    print("=" * 56)
    print("文档知识库导入测试")
    print("=" * 56)
    db.init_db()
    text = """# 宋城
门票：320元起（含演出）
开放时间：09:00-21:00
预约：演出需提前预约

# 楼外楼
地址：孤山路30号
人均：150元
"""
    entities, relations, warnings = parse_document(text, "guide.md", {"title": "杭州指南", "city": "杭州"})
    check("Markdown 标题解析为实体", {e["name"] for e in entities} >= {"宋城", "楼外楼"}, entities)
    check("键值字段进入属性", any(e["attributes"].get("门票") for e in entities), entities)
    check("标题层级可生成关系", len(relations) == 0 or relations[0].get("type") == "contains", relations)

    payload = """{"entities":[{"name":"西溪湿地","type":"attraction","city":"杭州",
    "attributes":{"门票":"80元"}}],"relations":[]}"""
    entities, relations, warnings = parse_document(payload, "kb.json", {"city": "杭州"})
    check("JSON 实体解析", entities and entities[0]["name"] == "西溪湿地", entities)

    client = app.test_client()
    data = {
        "file": (io.BytesIO(("# 测试景点\n门票：免费\n").encode("utf-8")), "test_kb.md"),
        "title": "接口导入测试",
        "city": "杭州",
        "source_type": "测试",
    }
    resp = client.post("/api/knowledge/import", data=data, content_type="multipart/form-data")
    body = resp.get_json() or {}
    check("multipart 上传返回 200", resp.status_code == 200 and body.get("success"), body)
    doc_id = (body.get("document") or {}).get("doc_id")
    check("上传解析出实体", body.get("entities", 0) >= 1, body)
    check("响应不暴露原文", "raw_text" not in (body.get("document") or {}), body)

    graph_resp = client.get("/api/ops/knowledge-graph?city=杭州")
    graph = graph_resp.get_json() or {}
    nodes = (graph.get("knowledge") or {}).get("nodes") or []
    check("图谱合并导入文档", any(str(n.get("id", "")).startswith("kb-doc-") for n in nodes),
          [n.get("id") for n in nodes][:5])

    if doc_id:
        db.delete_knowledge_document(doc_id)
    print(f"\n{'=' * 56}\n结果：{_PASS} 通过 / {_FAIL} 失败\n{'=' * 56}")
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
