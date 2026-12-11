# -*- coding: utf-8 -*-
"""
社区发布的基础内容审核：挡住明显的广告引流、联系方式、辱骂。

定位：这是“最低限度护栏”，不是完整内容安全系统。规则可审计、可扩展，
但不能替代人工审核；被拦下的内容不会入库。

返回：{"ok": bool, "categories": ["手机号", ...]}
"""

from __future__ import annotations

import re
import unicodedata

# 手机号 / 身份证号（只做明显的连续数字，不追求完美）
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_ID_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")

# 广告/引流/诈骗（不包含政治词；这类词表应由运营按平台规则维护）
_SPAM_TERMS = (
    "加微信", "加v", "加V", "加我微信", "私聊我", "扫码领取", "免费领取",
    "代购", "刷单", "返利", "博彩", "赌博", "贷款", "办证", "发票",
    "兼职日结", "日结兼职", "点击链接领取", "内部渠道", "稳赚",
)

# 明确辱骂（小样本，避免把“垃圾景区”这类普通吐槽误杀）
_ABUSE_TERMS = (
    "傻逼", "操你", "去死", "狗东西", "滚你妈",
)

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")


def moderate_text(*parts) -> dict:
    text = "\n".join(str(p or "") for p in parts)
    text = _ZERO_WIDTH_RE.sub("", unicodedata.normalize("NFKC", text))
    categories = []
    if _PHONE_RE.search(text):
        categories.append("手机号")
    if _ID_RE.search(text):
        categories.append("身份证号")
    low = text.lower()
    if any(term.lower() in low for term in _SPAM_TERMS):
        categories.append("广告/引流")
    if any(term in text for term in _ABUSE_TERMS):
        categories.append("辱骂")
    # 去重且保持顺序
    categories = list(dict.fromkeys(categories))
    return {"ok": not categories, "categories": categories}


def moderation_error(categories) -> str:
    cats = "、".join(categories or []) or "不适合发布的内容"
    return f"内容包含{cats}，请修改后再发布（不要留联系方式或广告引流信息）"
