# -*- coding: utf-8 -*-
"""
行程分享测试：公开链接要能打开、能计数、能防 XSS、过期/非法 token 要如实 404。

覆盖：
  1. POST /api/share/plan 返回 token/path/url，内容过短被拒；
  2. GET /s/<token> 200，返回只读 HTML；标题/正文里的 HTML 被转义（XSS）；
  3. 访问两次，views +2；
  4. 非法 token、过期 token 返回 404；
  5. 创建者可删除，删除后 404；非创建者删不掉。

用 data/ 下的临时库，不碰主库、不启动服务、不调模型。

运行：  python server/test_share_plan.py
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

_TEST_DB = os.path.join(_ROOT, "data", "_test_share_plan.db")
os.environ["SMARTTOURISM_DB"] = _TEST_DB
os.environ.setdefault("SMARTTOURISM_MEMORY", "0")
os.environ.setdefault("SMARTTOURISM_LLM_CACHE", "0")

import app as A  # noqa: E402
import database as db  # noqa: E402

_PASS = 0
_FAIL = 0
CONTENT = "第一天：西湖\n- 苏堤春晓\n- 断桥残雪\n\n第二天：灵隐寺"
OWNER = "anon_" + "a" * 32
OTHER = "anon_" + "b" * 32


def check(name, cond, extra=""):
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  [PASS] {name}")
    else:
        _FAIL += 1
        print(f"  [FAIL] {name}" + (f"  ({extra})" if extra else ""))


def main():
    print("=" * 56)
    print("行程分享测试")
    print("=" * 56)
    db.init_db()
    c = A.app.test_client()

    # 内容过短
    r = c.post("/api/share/plan", json={"title": "x", "content": "太短"})
    check("内容过短 400", r.status_code == 400, r.status_code)

    # 正常创建
    r = c.post("/api/share/plan", json={
        "title": "杭州 3 天行程", "city": "杭州", "days": 3,
        "content": CONTENT, "user_id": OWNER,
    })
    body = r.get_json() or {}
    check("创建成功 200", r.status_code == 200 and body.get("success") is True, body)
    token = body.get("token") or ""
    check("token 为 16 位 hex", len(token) == 16 and all(ch in "0123456789abcdef" for ch in token), token)
    check("path 为 /s/<token>", body.get("path") == "/s/" + token, body.get("path"))
    check("url 含 /s/ 路径", "/s/" + token in (body.get("url") or ""), body.get("url"))

    # 公开页
    page = c.get("/s/" + token)
    html = page.get_data(as_text=True)
    check("公开页 200", page.status_code == 200, page.status_code)
    check("含标题", "杭州 3 天行程" in html, html[:120])
    check("列表项被渲染", "<li>苏堤春晓</li>" in html, html[:200])
    check("不出现 user_id", OWNER not in html, "html 泄露 uid")
    check("noindex", "noindex" in html, "缺 robots")

    # 访问计数
    c.get("/s/" + token)
    saved = db.get_shared_plan(token)
    check("两次访问 views=2", saved and int(saved.get("views") or 0) == 2, saved and saved.get("views"))

    # XSS：标题/正文都转义
    r = c.post("/api/share/plan", json={
        "title": "<script>alert(1)</script>",
        "content": "<img src=x onerror=alert(2)> 第一天到杭州，晚上去河坊街吃小吃",
        "user_id": OWNER,
    })
    xss_token = (r.get_json() or {}).get("token")
    xhtml = c.get("/s/" + xss_token).get_data(as_text=True)
    check("标题脚本被转义", "<script>alert(1)</script>" not in xhtml and "&lt;script&gt;" in xhtml, xhtml[:200])
    check("正文标签被转义", "<img src=x" not in xhtml and "&lt;img" in xhtml, xhtml[:200])

    # 非法 / 过期
    check("非法 token 404", c.get("/s/not-a-token").status_code == 404)
    r = c.post("/api/share/plan", json={"title": "过期测试", "content": CONTENT, "user_id": OWNER})
    exp_token = (r.get_json() or {}).get("token")
    conn = db.get_connection()
    conn.execute("UPDATE shared_plans SET expires_at = '2000-01-01 00:00:00' WHERE token = ?", (exp_token,))
    conn.commit()
    conn.close()
    check("过期 token 404", c.get("/s/" + exp_token).status_code == 404)

    # 删除
    r = c.delete(f"/api/share/plan/{token}?user_id={OWNER}")
    check("创建者可删除", r.status_code == 200 and (r.get_json() or {}).get("success") is True, r.get_json())
    check("删除后 404", c.get("/s/" + token).status_code == 404)
    r = c.delete(f"/api/share/plan/{xss_token}?user_id={OTHER}")
    check("非创建者删不掉", r.status_code == 404, r.status_code)

    for suffix in ("", "-wal", "-shm"):
        try:
            p = _TEST_DB + suffix
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            pass

    print(f"\n{'=' * 56}\n行程分享: {_PASS} passed / {_FAIL} failed\n{'=' * 56}")
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
