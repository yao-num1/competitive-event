# -*- coding: utf-8 -*-
"""
社区内容安全测试：发布前挡广告/联系方式/辱骂，举报进队列，管理员能下架。

覆盖：
  1. 单元规则：正常内容放行；手机号 / 加微信 / 辱骂被拦；
  2. POST 发布被拦返回 422 + moderation_blocked，且不入库；
  3. 正常发布成功；
  4. 另一用户举报成功；重复举报不新增；
  5. 管理员举报队列可读；管理员下架后列表消失、举报变 resolved；
  6. 举报不存在帖子 404。

用 data/ 下的临时库，不启动服务、不调模型。
运行：  python server/test_moderation.py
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

_TEST_DB = os.path.join(_ROOT, "data", "_test_moderation.db")
os.environ["SMARTTOURISM_DB"] = _TEST_DB
os.environ.setdefault("SMARTTOURISM_MEMORY", "0")
os.environ.setdefault("SMARTTOURISM_LLM_CACHE", "0")
os.environ.setdefault("SMARTTOURISM_SEED_COMMUNITY", "0")

import app as A  # noqa: E402
import database as db  # noqa: E402
import moderation as mod  # noqa: E402

_PASS = 0
_FAIL = 0
OWNER = "anon_" + "a" * 32
REPORTER = "anon_" + "b" * 32


def check(name, cond, extra=""):
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  [PASS] {name}")
    else:
        _FAIL += 1
        print(f"  [FAIL] {name}" + (f"  ({extra})" if extra else ""))


def clear():
    conn = db.get_connection()
    conn.execute("DELETE FROM community_reports")
    conn.execute("DELETE FROM community_reactions")
    conn.execute("DELETE FROM community_posts")
    conn.commit()
    conn.close()


def main():
    print("=" * 56)
    print("社区内容安全测试")
    print("=" * 56)
    db.init_db()
    clear()
    c = A.app.test_client()

    # 1) 规则
    check("正常内容放行", mod.moderate_text("杭州两天亲子路线，西湖和良渚")["ok"] is True)
    r = mod.moderate_text("加微信 13800138000 领攻略")
    check("手机号被拦", "手机号" in r["categories"], r)
    check("加微信被拦", "广告/引流" in r["categories"], r)
    r = mod.moderate_text("你这个傻逼景区")
    check("辱骂被拦", "辱骂" in r["categories"], r)
    r = mod.moderate_text("加\u200b微信")
    check("零宽字符混淆也能拦", "广告/引流" in r["categories"], r)

    # 2) 发布拦截
    r = c.post("/api/community/posts", json={
        "title": "加微信领攻略", "content": "加微信 13800138000，免费领取内部渠道",
        "category": "route", "user_id": OWNER,
    })
    body = r.get_json() or {}
    check("发布被拦 422", r.status_code == 422 and body.get("code") == "moderation_blocked", body)
    check("被拦内容不入库", db.list_community_posts(OWNER) == [], db.list_community_posts(OWNER))

    # 3) 正常发布
    r = c.post("/api/community/posts", json={
        "title": "杭州亲子两日慢路线", "content": "第一天西湖，第二天良渚，午后留休息时间。",
        "tag": "亲子", "category": "route", "user_id": OWNER,
    })
    body = r.get_json() or {}
    pid = (body.get("post") or {}).get("id")
    check("正常发布成功", r.status_code == 200 and pid, body)

    # 4) 举报
    r = c.post(f"/api/community/posts/{pid}/report", json={"user_id": REPORTER, "reason": "疑似广告"})
    check("举报成功", r.status_code == 200 and (r.get_json() or {}).get("success"), r.get_json())
    c.post(f"/api/community/posts/{pid}/report", json={"user_id": REPORTER, "reason": "补充原因"})
    conn = db.get_connection()
    n = conn.execute("SELECT COUNT(*) FROM community_reports WHERE post_id = ?", (pid,)).fetchone()[0]
    conn.close()
    check("重复举报不新增", n == 1, n)
    check("举报不存在帖子 404",
          c.post("/api/community/posts/cp_missing/report", json={"user_id": REPORTER, "reason": "广告"}).status_code == 404)

    # 5) 管理员队列 / 下架
    r = c.get("/api/community/reports?status=open")
    body = r.get_json() or {}
    check("管理员能读举报队列", r.status_code == 200 and body.get("total") == 1, body)
    check("队列带帖子标题", (body.get("reports") or [{}])[0].get("post_title") == "杭州亲子两日慢路线", body)
    r = c.post(f"/api/community/posts/{pid}/admin-delete")
    check("管理员下架成功", r.status_code == 200 and (r.get_json() or {}).get("success"), r.get_json())
    check("下架后列表消失", db.list_community_posts(REPORTER) == [], db.list_community_posts(REPORTER))
    r = c.get("/api/community/reports?status=resolved")
    check("举报变 resolved", (r.get_json() or {}).get("total") == 1, r.get_json())

    for suffix in ("", "-wal", "-shm"):
        try:
            p = _TEST_DB + suffix
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            pass

    print(f"\n{'=' * 56}\n社区内容安全: {_PASS} passed / {_FAIL} failed\n{'=' * 56}")
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
