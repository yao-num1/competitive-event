# -*- coding: utf-8 -*-
"""
部署前自检：把“上线才会发现”的问题在本地一次跑完。

用法：
    python server/check_deploy.py            # 生产口径（要求 production / https / 反代）
    python server/check_deploy.py --local    # 本地口径（放宽环境要求，仍查文件/DB/路由）

检查项：
  1. Python 与核心依赖；
  2. 生产环境变量（ENV / PUBLIC_BASE_URL / TRUST_PROXY / ADMIN_TOKEN / 密钥）；
  3. 静态资源（index / manifest / sw / 图标 / 数字名片 / Nginx / systemd）；
  4. SQLite 可写与关键表；
  5. 路由冒烟（/、/manifest.json、/sw.js、/api/health、数字名片、失效分享 404、社区列表）。

退出码：有 FAIL 返回 1；只有 WARN 返回 0。不打印任何密钥。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse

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

_RESULTS = []


def add(level, name, detail=""):
    _RESULTS.append((level, name, detail))
    icon = {"PASS": "✅", "WARN": "⚠️ ", "FAIL": "❌"}.get(level, "•")
    print(f"  {icon} {name}" + (f"  —  {detail}" if detail else ""))


def is_prod():
    return os.getenv("SMARTTOURISM_ENV", "development").lower() == "production"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--local", action="store_true", help="本地口径：放宽 production/https 要求")
    args = parser.parse_args()
    local = args.local

    print("=" * 64)
    print("SmartTourism 部署前自检" + ("（本地口径）" if local else "（生产口径）"))
    print("=" * 64)

    # 1) Python
    print("\n[1] 运行时")
    ok_py = sys.version_info >= (3, 10)
    add("PASS" if ok_py else "FAIL", f"Python {sys.version.split()[0]}", "需要 3.10+")
    for mod in ("flask", "requests"):
        try:
            __import__(mod)
            add("PASS", f"依赖 {mod}")
        except Exception:
            add("FAIL", f"依赖 {mod}", "未安装")
    for mod in ("waitress", "gunicorn"):
        try:
            __import__(mod)
            add("PASS", f"生产 WSGI {mod}")
        except Exception:
            add("WARN", f"生产 WSGI {mod}", "未安装；生产建议 waitress/gunicorn")

    # 2) 环境变量
    print("\n[2] 环境变量")
    prod = is_prod()
    if prod:
        add("PASS", "SMARTTOURISM_ENV=production")
    else:
        add("WARN" if local else "FAIL", "SMARTTOURISM_ENV 不是 production",
            "公网必须 production，否则显式 uid 兼容模式仍开放")

    public_base = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if not public_base:
        add("WARN" if local else "FAIL", "PUBLIC_BASE_URL 为空", "分享链接会拼成 127.0.0.1")
    else:
        parsed = urllib.parse.urlparse(public_base)
        good = parsed.scheme == "https" and parsed.hostname not in ("localhost", "127.0.0.1", None)
        add("PASS" if good else ("WARN" if local else "FAIL"),
            f"PUBLIC_BASE_URL={public_base}", "需要公网 https 域名" if not good else "")

    trust_proxy = os.getenv("SMARTTOURISM_TRUST_PROXY", "0").lower() in ("1", "true", "yes", "on")
    add("PASS" if trust_proxy else "WARN", "SMARTTOURISM_TRUST_PROXY",
        "Nginx 后建议设为 1，否则识别不到 https/host" if not trust_proxy else "")

    admin_token = bool((os.getenv("SMARTTOURISM_ADMIN_TOKEN") or "").strip())
    add("PASS" if admin_token else "WARN", "SMARTTOURISM_ADMIN_TOKEN",
        "公网访问 /admin 需要；未设置时仅本机可读" if not admin_token else "")

    # 3) 静态资源
    print("\n[3] 静态资源与部署文件")
    static_dir = os.path.join(_ROOT, "dashboard")
    for rel in ("index.html", "digital-card.html", "manifest.json", "sw.js",
                "icon-192.png", "icon-512.png", "lib/qrcode.min.js"):
        path = os.path.join(static_dir, rel.replace("/", os.sep))
        add("PASS" if os.path.exists(path) else "FAIL", f"dashboard/{rel}")
    for rel in ("deploy/nginx-smarttourism.conf", "deploy/smarttourism.service"):
        path = os.path.join(_ROOT, rel.replace("/", os.sep))
        add("PASS" if os.path.exists(path) else "WARN", rel)

    nginx = os.path.join(_ROOT, "deploy", "nginx-smarttourism.conf")
    if os.path.exists(nginx):
        text = open(nginx, encoding="utf-8", errors="replace").read()
        add("PASS" if "X-Forwarded-Proto" in text else "WARN", "Nginx 透传 X-Forwarded-Proto")
        add("PASS" if "X-Forwarded-Host" in text else "WARN", "Nginx 透传 X-Forwarded-Host")
        add("PASS" if "limit_req" in text else "WARN", "Nginx 限流")
        add("PASS" if "client_max_body_size" in text else "WARN", "Nginx 上传上限")

    # 4) 导入 app 前关掉示例数据写入，避免自检污染生产库
    os.environ["SMARTTOURISM_SEED_COMMUNITY"] = "0"
    try:
        import app as A  # noqa: E402
        import database as db  # noqa: E402
    except Exception as e:  # noqa: BLE001
        add("FAIL", "导入 server/app.py", str(e)[:200])
        _summary()
        return 1

    print("\n[4] 数据库")
    add("PASS" if A.DB_READY else "FAIL", "DB_READY", A.DB_ERROR[:200] if not A.DB_READY else "")
    db_path = db.get_db_path()
    add("PASS" if os.path.exists(db_path) else "FAIL", f"数据库文件 {db_path}")
    db_dir = os.path.dirname(db_path) or "."
    add("PASS" if os.access(db_dir, os.W_OK) else "WARN", "数据库目录可写", db_dir)
    try:
        conn = db.get_connection()
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        conn.close()
        for t in ("sessions", "messages", "user_store", "task_events",
                  "shared_plans", "community_posts", "community_reactions", "community_reports"):
            add("PASS" if t in tables else "FAIL", f"表 {t}")
    except Exception as e:  # noqa: BLE001
        add("FAIL", "读取数据库表", str(e)[:200])

    api_key = bool((A.API_CONFIG or {}).get("api_key"))
    add("PASS" if api_key else "FAIL", "模型 API Key 已配置",
        "" if api_key else "未配置时 /api/chat 直接 401")

    # 5) 路由冒烟
    print("\n[5] 路由冒烟")
    try:
        c = A.app.test_client()
        checks = [
            ("/", 200, "首页"),
            ("/manifest.json", 200, "PWA manifest"),
            ("/sw.js", 200, "Service Worker"),
            ("/api/health", 200, "健康检查"),
            ("/digital-card.html", 200, "数字名片"),
            ("/s/not-a-real-token", 404, "失效分享应 404"),
            ("/api/community/posts", 200, "社区列表"),
        ]
        for path, expect, name in checks:
            r = c.get(path)
            add("PASS" if r.status_code == expect else "FAIL",
                f"{name} {path}", f"HTTP {r.status_code}，期望 {expect}")
        home = c.get("/").get_data(as_text=True)
        add("PASS" if "/manifest.json" in home else "FAIL", "首页引用 manifest")
        add("PASS" if "sw.js" in home else "FAIL", "首页注册 service worker")
        manifest = c.get("/manifest.json").get_json(silent=True) or {}
        add("PASS" if manifest.get("start_url") == "/" and manifest.get("icons") else "FAIL",
            "manifest 字段完整")
        sw = c.get("/sw.js").get_data(as_text=True)
        add("PASS" if "CACHE_NAME" in sw and "/api/" in sw else "FAIL", "sw 有缓存策略")
    except Exception as e:  # noqa: BLE001
        add("FAIL", "路由冒烟异常", str(e)[:200])

    return _summary()


def _summary():
    print("\n" + "=" * 64)
    counts = {k: sum(1 for x in _RESULTS if x[0] == k) for k in ("PASS", "WARN", "FAIL")}
    print(f"结果：PASS {counts['PASS']} · WARN {counts['WARN']} · FAIL {counts['FAIL']}")
    if counts["FAIL"]:
        print("有 FAIL 项，先修完再上线。")
        return 1
    print("没有 FAIL；WARN 项按部署环境决定是否处理。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
