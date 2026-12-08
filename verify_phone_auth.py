"""手机号账号 + 短信验证码端到端验收（本地自用模式，不触发真实短信）。

    python verify_phone_auth.py

覆盖：手机号/密码校验、发码限频、验证码用途绑定/用完即焚/错码作废、
注册/登录/找回密码、登录连错锁定、管理员用户列表与日志、改账写操作密码拦截。
测试库写在系统临时目录，不碰本地 users.db；跑完自动关闭测试服务。
"""
from __future__ import annotations

import http.cookiejar
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent
TMP_DB = Path(tempfile.gettempdir()) / "ra_phone_auth_verify.db"
if TMP_DB.exists():
    TMP_DB.unlink()
os.environ["USER_DB_PATH"] = str(TMP_DB)
os.environ["RA_SMS_MODE"] = "none"       # 自用模式：dev_code 回显，不发真短信
os.environ["RA_REGISTER_ENABLED"] = "true"
os.environ["OPS_TOKEN"] = "verify-local-token"
sys.path.insert(0, str(BASE))

import uvicorn  # noqa: E402
import user_store as us  # noqa: E402
import sms_auth as sa  # noqa: E402
import webapp  # noqa: E402

PHONE = "13900001234"
OTHER = "13900005678"
ADMIN = "13900000001"
LOCK = "13900009999"
PORT = 8137
BASE_URL = f"http://127.0.0.1:{PORT}"

PASS = 0
FAIL = 0


def ck(name: str, cond: bool, extra: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  OK   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {extra}")


def opener():
    cj = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))


def call(op, path: str, data=None, headers=None):
    body = json.dumps(data).encode() if data is not None else None
    h = {"Content-Type": "application/json"}
    h.update(headers or {})
    req = urllib.request.Request(BASE_URL + path, data=body, headers=h)
    try:
        r = op.open(req, timeout=10)
        return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "{}")
        except Exception:  # noqa: BLE001
            return e.code, {}


def rewind_sms(phone: str) -> None:
    """把该手机号的发码时间往前拨 61 秒，绕过 60 秒限频做验收。"""
    when = (datetime.now() - timedelta(seconds=61)).strftime("%Y-%m-%d %H:%M:%S")
    with sqlite3.connect(TMP_DB) as con:
        con.execute("UPDATE sms_codes SET created_at=? WHERE phone=?", (when, phone))


def send(op, phone: str, purpose: str) -> str:
    rewind_sms(phone)
    st, d = call(op, "/api/auth/send-code", {"phone": phone, "purpose": purpose})
    assert st == 200 and d.get("dev_code"), (st, d)
    return d["dev_code"]


def main() -> None:
    server = uvicorn.Server(uvicorn.Config(webapp.app, host="127.0.0.1", port=PORT, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    if not server.started:
        raise SystemExit("测试服务启动失败")

    try:
        print("\n[1] 配置与基础校验")
        anon = opener()
        st, cfg = call(anon, "/api/auth/config")
        ck("配置接口可用且回显自用模式", st == 200 and cfg.get("sms_mode") == "none")
        ck("配置不泄露短信密钥", "ACCESS_KEY" not in json.dumps(cfg).upper())
        ck("手机号格式校验", us.validate_phone(PHONE) and not us.validate_phone("138001"))
        ck("密码须 8 位含字母数字", us.validate_password("abc123") is not None
           and us.validate_password("abcdefgh") is not None
           and us.validate_password("abc12345") is None)

        print("\n[2] 验证码规则")
        st, d = call(anon, "/api/auth/send-code", {"phone": "138", "purpose": "register"})
        ck("非法手机号拒发", st == 400)
        st, d = call(anon, "/api/auth/send-code", {"phone": PHONE, "purpose": "hack"})
        ck("非法用途拒发", st == 400)
        code = send(anon, PHONE, "register")
        ck("6 位数字验证码", len(code) == 6 and code.isdigit())
        st, d = call(anon, "/api/auth/send-code", {"phone": PHONE, "purpose": "register"})
        ck("同号 60 秒内拒重发", st == 400 and "频繁" in str(d))
        wrong = "000000" if code != "000000" else "111111"
        ck("错码提示剩余次数", "验证码错误" in str(sa.verify_code(PHONE, "register", wrong)))
        ck("正确码通过", sa.verify_code(PHONE, "register", code) is None)
        ck("用完即焚", "已失效" in str(sa.verify_code(PHONE, "register", code)))
        ck("注册码不能用于找回", sa.verify_code(PHONE, "reset", code) is not None)

        print("\n[3] 注册 / 登录 / 找回")
        code2 = send(anon, PHONE, "register")
        st, d = call(anon, "/api/auth/register", {"phone": PHONE, "password": "short1", "code": code2})
        ck("密码不合规拒绝注册", st == 400)
        ck("验码先于密码校验（码已烧掉）", "已失效" in str(sa.verify_code(PHONE, "register", code2)))
        code3 = send(anon, PHONE, "register")
        st, d = call(anon, "/api/auth/register", {"phone": PHONE, "password": "Pass12345", "code": code3})
        ck("手机号 + 验证码注册成功", st == 200 and d.get("ok"))
        st, d = call(anon, "/api/auth/register", {"phone": PHONE, "password": "Pass12345", "code": "000000"})
        ck("重复手机号拒绝注册", st == 409)
        st, d = call(anon, "/api/auth/login", {"phone": PHONE, "password": "Wrong12345"})
        ck("密码错登录失败", st == 401)
        user_op = opener()
        st, d = call(user_op, "/api/auth/login", {"phone": PHONE, "password": "Pass12345"})
        ck("手机号 + 密码登录成功", st == 200 and d["user"]["phone"] == PHONE)
        st, d = call(user_op, "/api/auth/me")
        ck("cookie 会话有效", st == 200 and d["user"]["phone"] == PHONE)
        code4 = send(anon, PHONE, "reset")
        st, d = call(anon, "/api/auth/forgot", {"phone": PHONE, "code": code4, "new_password": "Newpass123"})
        ck("短信验证码找回密码", st == 200 and d.get("ok"))
        st, d = call(user_op, "/api/auth/me")
        ck("重置后旧会话立即失效", st == 200 and d.get("user") is None)
        st, d = call(anon, "/api/auth/login", {"phone": PHONE, "password": "Newpass123"})
        ck("新密码可登录", st == 200)

        print("\n[4] 目的绑定 / 登录锁定")
        st, d = call(anon, "/api/auth/send-code", {"phone": PHONE, "purpose": "register"})
        ck("已注册手机号不再发注册码", st == 400)
        code5 = send(anon, OTHER, "register")
        ck("未注册手机号不能发找回码",
           call(anon, "/api/auth/send-code", {"phone": OTHER, "purpose": "reset"})[0] == 400)
        for i in range(5):
            st, _ = call(anon, "/api/auth/login", {"phone": LOCK, "password": "Wrong12345"})
        ck("连错 5 次锁定", st == 429)

        print("\n[5] 管理员 / 日志 / 写操作加固")
        us.create_user(ADMIN, "Admin12345", role="admin")
        admin_op = opener()
        st, d = call(admin_op, "/api/auth/login", {"phone": ADMIN, "password": "Admin12345"})
        ck("管理员登录", st == 200 and d["user"]["role"] == "admin")
        st, d = call(admin_op, "/api/admin/users")
        ck("用户列表按手机号展示", st == 200 and any(u["phone"] == PHONE for u in d["users"]))
        st, d = call(anon, "/api/admin/users")
        ck("非管理员访问用户管理被拒", st in (401, 403))
        uid = next(u["id"] for u in d["users"] if u["phone"] == PHONE) if st == 200 else None
        if uid is None:
            st, d = call(admin_op, "/api/admin/users")
            uid = next(u["id"] for u in d["users"] if u["phone"] == PHONE)
        st, d = call(admin_op, "/api/admin/users/reset", {"user_id": uid, "new_password": "Reset12345"})
        ck("管理员重置密码", st == 200 and d.get("ok"))
        st, d = call(admin_op, "/api/admin/logs?limit=100")
        acts = [x["action"] for x in d["logs"]]
        ck("注册/发码/登录/找回/重置均留痕",
           all(a in acts for a in ("register", "send_code", "login", "forgot_reset", "admin_reset_password")))
        ops_headers = {"X-Ops-Token": "verify-local-token"}
        st, _ = call(anon, "/api/reconcile/adjust/execute",
                     {"prop_id": "P1", "confirm_password": "Reset12345"}, ops_headers)
        ck("改账未登录被拒", st == 401)
        u2 = opener()
        call(u2, "/api/auth/login", {"phone": PHONE, "password": "Reset12345"})
        st, d = call(u2, "/api/reconcile/adjust/execute",
                     {"prop_id": "P1", "confirm_password": "wrongpw"}, ops_headers)
        ck("改账密码二次确认失败被拒", st == 403, str(d))
        st, d = call(admin_op, "/api/admin/logs?limit=10")
        ck("失败写操作也留痕", any(x["action"] == "reconcile_adjust_execute" and x["status"] == "fail"
                                  for x in d["logs"]))
    finally:
        server.should_exit = True
        t.join(timeout=5)
        try:
            TMP_DB.unlink()
        except OSError:
            pass

    print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
    raise SystemExit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
