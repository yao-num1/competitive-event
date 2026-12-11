# -*- coding: utf-8 -*-
"""本地知识库文档解析：把上传文档转成可图谱化的实体与关系。

支持 txt/md/csv/json，以及可选的 docx/pdf（依赖存在时）。
解析采用确定性规则，不依赖模型，保证导入结果可复核。
"""

from __future__ import annotations

import csv
import io
import json
import re
from typing import Any, Dict, List, Tuple

SUPPORTED_EXT = {".txt", ".md", ".markdown", ".csv", ".json", ".docx", ".pdf"}
MAX_TEXT = 200_000


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def extract_text(filename: str, data: bytes) -> Tuple[str, List[str]]:
    """根据扩展名抽取纯文本；未知格式直接按文本处理。"""
    warnings: List[str] = []
    ext = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""
    if ext == ".docx":
        try:
            from docx import Document
            doc = Document(io.BytesIO(data))
            parts = [p.text for p in doc.paragraphs if p.text.strip()]
            for table in doc.tables:
                for row in table.rows:
                    cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                    if cells:
                        parts.append(" | ".join(cells))
            return "\n".join(parts)[:MAX_TEXT], warnings
        except Exception as exc:  # noqa: BLE001
            return "", [f"DOCX 解析失败：{exc}"]
    if ext == ".pdf":
        for module in ("pypdf", "PyPDF2"):
            try:
                mod = __import__(module)
                reader = mod.PdfReader(io.BytesIO(data))
                pages = []
                for page in reader.pages[:80]:
                    pages.append(page.extract_text() or "")
                text = "\n".join(pages)
                if not text.strip():
                    warnings.append("PDF 未抽取到文字，可能是扫描件，需要 OCR")
                return text[:MAX_TEXT], warnings
            except ImportError:
                continue
            except Exception as exc:  # noqa: BLE001
                return "", [f"PDF 解析失败：{exc}"]
        return "", ["缺少 pypdf/PyPDF2 依赖，暂时无法解析 PDF"]
    text = _decode(data)
    return text[:MAX_TEXT], warnings


def _infer_type(name: str, context: str = "") -> str:
    text = f"{name} {context}"
    rules = (
        ("hotel", r"酒店|民宿|客栈|度假村|宾馆|住宿"),
        ("restaurant", r"餐厅|饭店|菜馆|小吃|美食|咖啡|茶馆|面馆|火锅"),
        ("transport", r"机场|车站|高铁|地铁|公交|码头|客运|交通"),
        ("policy", r"政策|公告|须知|规定|预约|限流|闭园|停运|门票规则"),
        ("attraction", r"景区|景点|公园|博物馆|寺|塔|古镇|街区|湿地|山|湖|乐园"),
        ("city", r"市|县|区|州|目的地"),
    )
    for entity_type, pattern in rules:
        if re.search(pattern, text):
            return entity_type
    return "document"


def _clean(value: Any, limit: int = 2000) -> str:
    return str(value or "").strip()[:limit]


def _normal_entity(raw: Dict[str, Any], default_city: str, source_url: str = "") -> Dict[str, Any] | None:
    name = _clean(raw.get("name") or raw.get("entity_name") or raw.get("title"), 160)
    if not name:
        return None
    attributes = raw.get("attributes")
    if not isinstance(attributes, dict):
        attributes = {}
        for key, value in raw.items():
            if key in ("name", "entity_name", "title", "type", "entity_type", "city",
                       "aliases", "confidence", "source_url", "attributes"):
                continue
            if value not in (None, ""):
                attributes[key] = _clean(value)
    aliases = raw.get("aliases") or []
    if isinstance(aliases, str):
        aliases = [part.strip() for part in re.split(r"[;,，；、]", aliases) if part.strip()]
    return {
        "name": name,
        "type": _clean(raw.get("type") or raw.get("entity_type") or
                       _infer_type(name, " ".join(str(v) for v in attributes.values())), 40),
        "city": _clean(raw.get("city") or default_city, 80),
        "attributes": {str(k)[:40]: _clean(v) for k, v in attributes.items() if _clean(v)},
        "aliases": [str(a)[:80] for a in aliases if str(a).strip()][:12],
        "confidence": float(raw.get("confidence") or 0.8),
        "source_url": _clean(raw.get("source_url") or source_url, 500),
    }


def _dedupe_entities(entities: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    merged: Dict[str, Dict[str, Any]] = {}
    for entity in entities:
        key = re.sub(r"[\s·•|｜\-—_/\\（）()\[\]【】「」]+", "", entity["name"].lower())
        if key in merged:
            merged[key]["attributes"].update(entity.get("attributes") or {})
            merged[key]["aliases"] = list(dict.fromkeys(
                merged[key].get("aliases", []) + entity.get("aliases", [])))
        else:
            merged[key] = entity
    return list(merged.values())


def _parse_json(text: str, meta: Dict[str, Any]) -> Tuple[List[dict], List[dict], List[str]]:
    warnings: List[str] = []
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        return [], [], [f"JSON 解析失败：{exc}"]
    if isinstance(payload, list):
        payload = {"entities": payload}
    entities = []
    for raw in payload.get("entities") or []:
        if isinstance(raw, dict):
            entity = _normal_entity(raw, meta.get("city", ""), meta.get("source_url", ""))
            if entity:
                entities.append(entity)
    relations = []
    for raw in payload.get("relations") or []:
        if not isinstance(raw, dict):
            continue
        source = _clean(raw.get("from") or raw.get("from_name") or raw.get("source"), 160)
        target = _clean(raw.get("to") or raw.get("to_name") or raw.get("target"), 160)
        if source and target:
            relations.append({"from": source, "to": target,
                              "type": _clean(raw.get("type") or raw.get("relation_type") or "related", 40),
                              "attributes": raw.get("attributes") if isinstance(raw.get("attributes"), dict) else {},
                              "confidence": float(raw.get("confidence") or 0.8)})
    if not entities:
        warnings.append("JSON 未发现 entities 数组")
    return _dedupe_entities(entities), relations, warnings


def _parse_csv(text: str, meta: Dict[str, Any]) -> Tuple[List[dict], List[dict], List[str]]:
    warnings: List[str] = []
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return [], [], ["CSV 没有表头"]
    fields = [f.strip() for f in reader.fieldnames if f]
    lower = {f.lower(): f for f in fields}
    name_key = next((lower[k] for k in ("name", "entity_name", "名称", "实体") if k in lower), fields[0])
    from_key = next((lower[k] for k in ("from", "from_name", "source", "起点") if k in lower), "")
    to_key = next((lower[k] for k in ("to", "to_name", "target", "终点") if k in lower), "")
    rel_key = next((lower[k] for k in ("relation_type", "relation", "关系") if k in lower), "")
    entities, relations = [], []
    for row in reader:
        if from_key and to_key and row.get(from_key) and row.get(to_key):
            relations.append({
                "from": _clean(row.get(from_key), 160),
                "to": _clean(row.get(to_key), 160),
                "type": _clean(row.get(rel_key) or "related", 40),
                "confidence": 0.8,
            })
            continue
        raw = {k: v for k, v in row.items() if k}
        entity = _normal_entity(raw, meta.get("city", ""), meta.get("source_url", ""))
        if entity:
            entities.append(entity)
    if not entities and not relations:
        warnings.append("CSV 未解析到实体或关系")
    return _dedupe_entities(entities), relations, warnings


def _parse_text(text: str, meta: Dict[str, Any]) -> Tuple[List[dict], List[dict], List[str]]:
    warnings: List[str] = []
    entities: List[dict] = []
    relations: List[dict] = []
    current = None
    stack: List[Tuple[int, str]] = []
    title = _clean(meta.get("title") or "导入文档", 160)

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        heading = re.match(r"^(#{1,6})\s+(.+)$", line)
        if heading:
            level, name = len(heading.group(1)), _clean(heading.group(2), 160)
            if not name:
                continue
            parent = ""
            while stack and stack[-1][0] >= level:
                stack.pop()
            if stack:
                parent = stack[-1][1]
            current = _normal_entity(
                {"name": name, "type": _infer_type(name, meta.get("city", "")),
                 "city": meta.get("city", ""), "attributes": {}},
                meta.get("city", ""), meta.get("source_url", ""))
            if current:
                entities.append(current)
                stack.append((level, name))
                if parent:
                    relations.append({"from": parent, "to": name, "type": "contains",
                                      "confidence": 0.9})
            continue
        key_value = re.match(r"^(?:[-*]\s*)?([^：:]{2,24})[：:]\s*(.+)$", line)
        if key_value and current:
            key = _clean(key_value.group(1), 40)
            value = _clean(key_value.group(2), 2000)
            if key and value:
                if key in ("城市", "city") and not current.get("city"):
                    current["city"] = value
                elif key in ("类型", "type"):
                    current["type"] = _infer_type(value, current["name"])
                else:
                    current["attributes"][key] = value
            continue
        if current:
            desc = current["attributes"].get("说明", "")
            if len(desc) < 1200:
                current["attributes"]["说明"] = (desc + ("\n" if desc else "") + line)[:1200]
        elif not entities:
            current = _normal_entity(
                {"name": title, "type": "document", "city": meta.get("city", ""),
                 "attributes": {"说明": line[:500]}},
                meta.get("city", ""), meta.get("source_url", ""))
            if current:
                entities.append(current)
    if not entities:
        warnings.append("文档未发现标题或结构化字段，仅保存原文")
    return _dedupe_entities(entities), relations, warnings


def parse_document(text: str, filename: str, meta: Dict[str, Any]) -> Tuple[List[dict], List[dict], List[str]]:
    ext = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""
    if ext == ".json":
        return _parse_json(text, meta)
    if ext == ".csv":
        return _parse_csv(text, meta)
    return _parse_text(text, meta)
