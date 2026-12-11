# -*- coding: utf-8 -*-
"""
社区服务端测试：帖子能发、别人能看、收藏/浏览数是真实的、只能删自己的。

覆盖：
  1. 发布 → 列表可见，作者是游客标识；is_mine 只对作者为 true；
  2. 收藏开关：anon2 收藏 favs=1，再点 favs=0；saved_by_me 跟随；
  3. 浏览数 +1 落库；
  4. 分类筛选；
  5. 非作者删不掉，作者能删，删后列表消失；
  6. 示例攻略只在空库灌一次，计数从 0 开始。

用 data/ 下的临时库，不碰主库、不启动服务、不调模型。

运行：  python server/test_community_api.py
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

_TEST_DB = os.path.join(_ROOT, "data", "_test_community.db")
os.environ["SMARTTOURISM_DB"] = _TEST_DB
os.environ.setdefault("SMARTTOURISM_MEMORY", "0")
os.environ.setdefault("SMARTTOURISM_LLM_CACHE", "0")
os.environ.setdefault("SMARTTOURISM_SEED_COMMUNITY", "1")

import app as A  # noqa: E402
import database as db  # noqa: E402

_PASS = 0
_FAIL = 0
OWNER = "anon_" + "1" * 32
OTHER = "anon_" + "2" * 32


def check(name, cond, extra=""):
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  [PASS] {name}")
    else:
        _FAIL += 1
        print(f"  [FAIL] {name}" + (f"  ({extra})" if extra else ""))


def clear_posts():
    conn = db.get_connection()
    conn.execute("DELETE FROM community_reports")
    conn.execute("DELETE FROM community_reactions")
    conn.execute("DELETE FROM community_posts")
    conn.commit()
    conn.close()


def main():
    print("=" * 56)
    print("社区服务端测试")
    print("=" * 56)
    db.init_db()
    clear_posts()
    c = A.app.test_client()

    # 发布
    r = c.post("/api/community/posts", json={
        "title": "周末杭州亲子两日", "content": "第一天西湖，第二天良渚，节奏放慢，孩子很喜欢。",
        "tag": "亲子路线", "category": "route", "user_id": OWNER,
    })
    body = r.get_json() or {}
    check("发布成功", r.status_code == 200 and body.get("success") is True, body)
    post = body.get("post") or {}
    pid = post.get("id")
    check("作者是游客标识", str(post.get("author", "")).startswith("游客"), post.get("author"))
    check("初始浏览/收藏为 0", post.get("views") == 0 and post.get("favs") == 0, post)

    # 列表 / 身份
    r = c.get(f"/api/community/posts?user_id={OWNER}")
    posts = (r.get_json() or {}).get("posts") or []
    mine = next((p for p in posts if p.get("id") == pid), None)
    check("作者能看到自己的帖子", mine is not None, posts)
    check("作者 is_mine=true", bool(mine and mine.get("is_mine")), mine)
    r = c.get(f"/api/community/posts?user_id={OTHER}")
    other = next((p for p in ((r.get_json() or {}).get("posts") or []) if p.get("id") == pid), None)
    check("别人看 is_mine=false", bool(other) and not other.get("is_mine"), other)

    # 收藏开关
    r = c.post(f"/api/community/posts/{pid}/favorite", json={"user_id": OTHER})
    d = r.get_json() or {}
    check("收藏 favs=1", d.get("success") and d.get("saved") is True and d.get("favs") == 1, d)
    r = c.post(f"/api/community/posts/{pid}/favorite", json={"user_id": OTHER})
    d = r.get_json() or {}
    check("再点取消 favs=0", d.get("success") and d.get("saved") is False and d.get("favs") == 0, d)
    # 再收一次，供后面浏览测试
    c.post(f"/api/community/posts/{pid}/favorite", json={"user_id": OTHER})

    # 浏览
    r = c.post(f"/api/community/posts/{pid}/view")
    check("浏览 +1", (r.get_json() or {}).get("views") == 1, r.get_json())
    r = c.post(f"/api/community/posts/{pid}/view")
    check("浏览 +2", (r.get_json() or {}).get("views") == 2, r.get_json())

    # 分类筛选
    r = c.get(f"/api/community/posts?category=food&user_id={OWNER}")
    check("分类筛选生效", all(p.get("category") == "food" for p in ((r.get_json() or {}).get("posts") or [])), r.get_json())

    # 删除权限
    r = c.delete(f"/api/community/posts/{pid}?user_id={OTHER}")
    check("别人删不掉", r.status_code == 404, r.status_code)
    r = c.delete(f"/api/community/posts/{pid}?user_id={OWNER}")
    check("作者能删", r.status_code == 200 and (r.get_json() or {}).get("success") is True, r.get_json())
    r = c.get(f"/api/community/posts?user_id={OWNER}")
    check("删后列表为空", ((r.get_json() or {}).get("posts") or []) == [], r.get_json())

    # 示例攻略：空库灌一次，计数为 0
    n1 = db.seed_community_posts()
    n2 = db.seed_community_posts()
    check("空库灌 4 条示例", n1 == 4, n1)
    check("重复调用不重复灌", n2 == 0, n2)
    r = c.get(f"/api/community/posts?user_id={OWNER}")
    seeds = (r.get_json() or {}).get("posts") or []
    check("示例帖来源标 seed", bool(seeds) and all(p.get("source") == "seed" for p in seeds), seeds[:1])
    check("示例帖计数从 0 开始", all(p.get("views") == 0 and p.get("favs") == 0 for p in seeds), seeds[:1])

    for suffix in ("", "-wal", "-shm"):
        try:
            p = _TEST_DB + suffix
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            pass

    print(f"\n{'=' * 56}\n社区服务端: {_PASS} passed / {_FAIL} failed\n{'=' * 56}")
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
