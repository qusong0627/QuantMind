#!/usr/bin/env python3
"""确保 Huntly 存在后端可用的服务账号（幂等）。

背景（2026-12-01 事故）：后端以 HUNTLY_USERNAME/HUNTLY_PASSWORD 登录 Huntly
（默认 changeme）。Huntly 库若已被自建账号占用（isUserSet=true 不再 signup），
默认账号不存在 → signin 500 InternalAuthenticationServiceException →
资讯中心「加载失败: Huntly signin failed」。

本脚本：
  1) 读 Huntly SQLite（默认 /data/huntly/db.sqlite）users 表；
  2) 目标用户不存在 → 用 bcrypt 哈希写入（容器/宿主均可，需 bcrypt 库）；
  3) 调用 /api/auth/signin 验证凭据可用；
  4) 密码为空时自动生成并打印需要写入 .env 的一行（脚本不写宿主 .env）。

用法（容器内）:
  docker exec quantmind python3 /app/scripts/ensure_huntly_service.py
  HUNTLY_USERNAME=qm-backend HUNTLY_PASSWORD=xxx python3 scripts/ensure_huntly_service.py --check

退出码: 0=就绪或已修复；1=失败（见 stderr）。
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import secrets
import sqlite3
import sys
import urllib.error
import urllib.request

DB_PATH = os.getenv("HUNTLY_SQLITE_PATH", "/data/huntly/db.sqlite")
BASE_URL = os.getenv("HUNTLY_BASE_URL", "http://quantmind-huntly").rstrip("/")
USERNAME = (os.getenv("HUNTLY_USERNAME", "") or "").strip() or "changeme"
PASSWORD = (os.getenv("HUNTLY_PASSWORD", "") or "").strip()
CHECK_ONLY = "--check" in sys.argv


def _now() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.execute("pragma busy_timeout=15000")
    return conn


def _hash(password: str) -> str:
    try:
        import bcrypt  # type: ignore
    except Exception:  # noqa: BLE001
        print("[ERR] 缺少 bcrypt 库（请在 quantmind 容器内执行）", file=sys.stderr)
        raise SystemExit(1)
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(10)).decode()


def _signin_ok(username: str, password: str) -> tuple[bool, str]:
    body = json.dumps({"username": username, "password": password}).encode()
    req = urllib.request.Request(
        f"{BASE_URL}/api/auth/signin",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            payload = r.read().decode("utf-8", "replace")
            ok = r.status == 200 and ('"code":0' in payload or "auth_token=" in str(r.headers))
            return ok, payload[:200]
    except urllib.error.HTTPError as e:
        return False, e.read().decode("utf-8", "replace")[:200]
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


def main() -> int:
    if not os.path.isfile(DB_PATH):
        print(f"[SKIP] Huntly 数据库不存在: {DB_PATH}（未部署 Huntly 属正常）")
        return 0

    global PASSWORD
    generated = False
    if not PASSWORD:
        PASSWORD = secrets.token_urlsafe(18)
        generated = True
        print(f"[GEN] HUNTLY_PASSWORD 为空，已生成: {PASSWORD}")
        print("      请把下面一行写入宿主 .env 后重建 quantmind：")
        print(f"      HUNTLY_USERNAME={USERNAME}")
        print(f"      HUNTLY_PASSWORD={PASSWORD}")

    conn = _connect()
    try:
        row = conn.execute(
            "select id, username from users where username = ? limit 1", (USERNAME,)
        ).fetchone()
        if row is None:
            if CHECK_ONLY:
                print(f"[FAIL] users 表无 {USERNAME}")
                return 1
            nid = (conn.execute("select max(id) from users").fetchone()[0] or 0) + 1
            now = _now()
            conn.execute(
                "insert into users (id, created_at, last_login_at, password, updated_at, username)"
                " values (?,?,?,?,?,?)",
                (nid, now, None, _hash(PASSWORD), now, USERNAME),
            )
            conn.commit()
            print(f"[OK] 已创建 Huntly 服务账号 {USERNAME}（id={nid}）")
        else:
            print(f"[INFO] Huntly 账号已存在: {USERNAME}（id={row[0]}），不改密码")
    finally:
        conn.close()

    if generated:
        print("[NOTE] 密码为本次新生成：写入 .env 并重建容器后 signin 才会成功")
        return 0

    ok, detail = _signin_ok(USERNAME, PASSWORD)
    if ok:
        print(f"[OK] Huntly signin 验证通过（{USERNAME}）")
        return 0
    print(f"[WARN] Huntly signin 失败（{USERNAME}）: {detail}", file=sys.stderr)
    print("[WARN] 若账号是历史自建账号，请把其真实密码写入 .env 的 HUNTLY_PASSWORD", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
