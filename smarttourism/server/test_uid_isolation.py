# -*- coding: utf-8 -*-
"""
身份隔离测试：生产环境不能靠改 user_id 读别人的数据。

规则：
  - 有登录令牌 → 以令牌为准；
  - 未登录 → 只接受 anon_<hex> 或历史游客 default；
  - 生产环境传任意 user_id（如 U_victim）一律落到 default，不能读别人；
  - 会话消息、会话列表按所有者校验；
  - 开发环境保留旧兼容（显式 uid 仍可用），避免本地调试/既有测试全部失效。

运行：  python server/test_uid_isolation.py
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

_TEST_DB = os.path.join(_ROOT, "data", "_test_uid_isolation.db")
os.environ["SMARTTOURISM_DB"] = _TEST_DB
os.environ["SMARTTOURISM_ENV"] = "production"
os.environ.setdefault("SMARTTOURISM_MEMORY", "0")
os.environ.setdefault("SMARTTOURISM_LLM_CACHE", "0")

import app as A  # noqa: E402
import database as db  # noqa: E402

_PASS = 0
_FAIL = 0
ANON1 = "anon_" + "1" * 32
ANON2 = "anon_" + "2" * 32
VICTIM = "U_victim_account"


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
    print("身份隔离测试（SMARTTOURISM_ENV=production）")
    print("=" * 56)
    db.init_db()
    c = A.app.test_client()
    old_env = A.APP_ENV
    A.APP_ENV = "production"
    try:
        # 1) 创建会话：显式传别人的 uid 不应生效
        r = c.post("/api/sessions", json={"user_id": VICTIM})
        s_victim = (r.get_json() or {}).get("session") or {}
        check("显式 U_victim 被落到 default", s_victim.get("user_id") == "default", s_victim)

        r = c.post("/api/sessions", json={"user_id": ANON1})
        s_anon = (r.get_json() or {}).get("session") or {}
        check("anon 身份被保留", s_anon.get("user_id") == ANON1, s_anon)

        # 2) 会话列表不能串号
        r = c.get(f"/api/sessions?user_id={VICTIM}")
        data = r.get_json() or {}
        ids = [s.get("session_id") for s in (data.get("sessions") or [])]
        check("列表回显 uid=default", data.get("user_id") == "default", data.get("user_id"))
        check("列表不含 anon1 的会话", s_anon.get("session_id") not in ids, ids)

        # 3) 用户数据隔离：anon1 写入，victim 读不到
        r = c.post("/api/user/booking", json={
            "booking_type": "itinerary", "user_id": ANON1,
            "title": "隔离测试行程", "city": "杭州", "days": 2, "content": "第一天西湖",
        })
        check("anon1 写入成功", r.status_code == 200 and (r.get_json() or {}).get("success") is True, r.get_json())

        r = c.get(f"/api/user/profile?user_id={ANON1}")
        own = ((r.get_json() or {}).get("data") or {}).get("itineraries") or []
        check("anon1 能读回自己的行程", any(x.get("title") == "隔离测试行程" for x in own), own)

        r = c.get(f"/api/user/profile?user_id={VICTIM}")
        other = ((r.get_json() or {}).get("data") or {}).get("itineraries") or []
        check("显式 U_victim 读不到 anon1 的数据", not any(x.get("title") == "隔离测试行程" for x in other), other)

        # 4) 会话消息按所有者校验
        sid = s_anon.get("session_id")
        check("anon1 能读自己的会话", c.get(f"/api/sessions/{sid}/messages?user_id={ANON1}").status_code == 200)
        check("anon2 读不到 anon1 的会话", c.get(f"/api/sessions/{sid}/messages?user_id={ANON2}").status_code == 404)
        check("显式 victim 也读不到", c.get(f"/api/sessions/{sid}/messages?user_id={VICTIM}").status_code == 404)

        r = c.put(f"/api/sessions/{sid}/summary?user_id={ANON2}", json={"summary": "x"})
        check("anon2 改不了 anon1 的摘要", r.status_code == 404, r.status_code)
        r = c.put(f"/api/sessions/{sid}/summary?user_id={ANON1}", json={"summary": "ok"})
        check("anon1 能改自己的摘要", r.status_code == 200, r.status_code)
        check("anon2 读不到 anon1 的会话行程",
              c.get(f"/api/sessions/{sid}/itineraries?user_id={ANON2}").status_code == 404)
        check("anon1 能读自己的会话行程",
              c.get(f"/api/sessions/{sid}/itineraries?user_id={ANON1}").status_code == 200)
        check("anon2 清不了 anon1 的对话",
              c.delete(f"/api/conversations/{sid}?user_id={ANON2}").status_code == 404)
        check("anon1 能清自己的对话",
              c.delete(f"/api/conversations/{sid}?user_id={ANON1}").status_code == 200)

        # 5) 开发环境保留兼容
        A.APP_ENV = "development"
        r = c.get(f"/api/user/profile?user_id={VICTIM}")
        check("开发环境显式 uid 仍可用（兼容）", r.status_code == 200, r.status_code)
    finally:
        A.APP_ENV = old_env
        for suffix in ("", "-wal", "-shm"):
            try:
                p = _TEST_DB + suffix
                if os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass

    print(f"\n{'=' * 56}\n身份隔离: {_PASS} passed / {_FAIL} failed\n{'=' * 56}")
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
