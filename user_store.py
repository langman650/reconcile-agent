"""用户体系与审计日志（手机号账号 + 短信验证码）。

与 score-analyzer 对齐的约定：
  - 手机号是唯一账号；日常登录手机号 + 密码，验证码只用于注册和重置密码。
  - 密码复杂度：>= 8 位且同时含字母和数字；后端必须再验一遍。
  - 验证码：6 位纯数字、5 分钟有效、用完即焚、与「手机号 + 用途」绑定、输错 5 次作废。
  - 限频：同号 60 秒 1 条、一天 5 条；登录连错 5 次锁 15 分钟。

独立 SQLite 库 users.db，不污染业务数据。密码 PBKDF2-HMAC-SHA256 加盐存储，
绝不落明文；会话 token 随机生成、服务端保存、7 天过期。
管理员重置或停用会让该用户所有设备立即下线。
所有写操作（改账/回滚/重置/登录失败等）都写 audit_logs，留痕不可删。
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("USER_DB_PATH") or (BASE / "users.db"))

_PBKDF2_ROUNDS = 120_000
_SESSION_TTL = 7 * 24 * 3600
_lock = threading.RLock()

PHONE_RE = re.compile(r"^1\d{10}$")
PASSWORD_MIN_LEN = 8
PASSWORD_HINT = "密码至少 8 位，需同时包含字母和数字"
LOGIN_MAX_FAILS = 5
LOGIN_LOCK_MINUTES = 15

SMS_CODE_LEN = 6
SMS_CODE_TTL_SECONDS = 300
SMS_CODE_MAX_FAILS = 5
SMS_SEND_INTERVAL_SECONDS = 60
SMS_DAILY_LIMIT = 5


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def normalize_phone(phone: str) -> str:
    """手机号规范化：全角转半角，去掉空格/零宽字符/横线括号。

    中文输入法打出的「１３３…」和从微信复制带进来的不可见字符，
    肉眼是 11 位、正则却匹配不上，这类脏数据不该让用户自己猜。
    """
    s = str(phone or "")
    s = "".join(chr(ord(c) - 0xFEE0) if 0xFF10 <= ord(c) <= 0xFF5A else c for c in s)
    return re.sub(r"[\s\u00A0\u200B-\u200D\uFEFF\-－—()（）]", "", s)


def validate_phone(phone: str) -> bool:
    return bool(PHONE_RE.match(normalize_phone(phone)))


def validate_password(password: str) -> str | None:
    """返回错误提示；None 表示通过。只两条规则，别加戏。"""
    p = str(password or "")
    if len(p) < PASSWORD_MIN_LEN:
        return PASSWORD_HINT
    if not re.search(r"[A-Za-z]", p) or not re.search(r"\d", p):
        return PASSWORD_HINT
    return None


@contextmanager
def _conn():
    with _lock:
        con = sqlite3.connect(DB_PATH, timeout=10, check_same_thread=False)
        con.row_factory = sqlite3.Row
        try:
            yield con
            con.commit()
        finally:
            con.close()


def init_db() -> None:
    with _conn() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS users(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          username TEXT NOT NULL UNIQUE,
          password_hash TEXT NOT NULL,
          role TEXT NOT NULL DEFAULT 'user',
          phone TEXT NOT NULL DEFAULT '',
          status TEXT NOT NULL DEFAULT 'active',
          created_at TEXT NOT NULL,
          last_login_at TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS sessions(
          token TEXT PRIMARY KEY,
          user_id INTEGER NOT NULL,
          created_at REAL NOT NULL,
          expires_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sms_codes(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          phone TEXT NOT NULL,
          purpose TEXT NOT NULL,
          code TEXT NOT NULL,
          created_at TEXT NOT NULL,
          expires_at TEXT NOT NULL,
          used INTEGER NOT NULL DEFAULT 0,
          fail_count INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_sms_lookup ON sms_codes(phone,purpose,id DESC);
        CREATE TABLE IF NOT EXISTS login_attempts(
          phone TEXT PRIMARY KEY,
          fail_count INTEGER NOT NULL DEFAULT 0,
          locked_until TEXT
        );
        CREATE TABLE IF NOT EXISTS audit_logs(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          ts TEXT NOT NULL,
          actor TEXT NOT NULL,
          action TEXT NOT NULL,
          target TEXT NOT NULL DEFAULT '',
          detail TEXT NOT NULL DEFAULT '',
          ip TEXT NOT NULL DEFAULT '',
          status TEXT NOT NULL DEFAULT 'ok'
        );
        CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_logs(ts DESC);
        """)
        # 老库平滑迁移：username 账号补 phone 列，不丢已有密码与审计日志
        cols = {r[1] for r in con.execute("PRAGMA table_info(users)")}
        if "phone" not in cols:
            con.execute("ALTER TABLE users ADD COLUMN phone TEXT NOT NULL DEFAULT ''")


# ---------------- 密码与哈希 ----------------

def hash_password(password: str) -> str:
    err = validate_password(password)
    if err:
        raise ValueError(err)
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8"), salt, _PBKDF2_ROUNDS)
    return f"pbkdf2${_PBKDF2_ROUNDS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        alg, rounds, salt_hex, hash_hex = str(stored).split("$")
        if alg != "pbkdf2":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8"),
                                 bytes.fromhex(salt_hex), int(rounds))
        return hmac.compare_digest(dk.hex(), hash_hex)
    except (ValueError, TypeError):
        return False


# ---------------- 用户管理 ----------------

def _public(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    phone = row["phone"] if "phone" in row.keys() else ""
    return {"id": row["id"], "username": phone or row["username"], "phone": phone,
            "role": row["role"], "status": row["status"],
            "created_at": row["created_at"], "last_login_at": row["last_login_at"]}


def create_user(phone: str, password: str, role: str = "user", **_legacy) -> dict:
    """手机号即账号。保留 **_legacy 只为兼容旧脚本，邮箱/安全问题均已废弃。"""
    p = str(phone or "").strip()
    if not validate_phone(p):
        raise ValueError("手机号格式不正确（11 位，1 开头）")
    if role not in ("admin", "user"):
        raise ValueError("角色只能是 admin 或 user")
    err = validate_password(password)
    if err:
        raise ValueError(err)
    with _conn() as con:
        if con.execute("SELECT 1 FROM users WHERE phone=? OR username=?", (p, p)).fetchone():
            raise ValueError("手机号已注册")
        con.execute(
            "INSERT INTO users(username,phone,password_hash,role,created_at) VALUES(?,?,?,?,?)",
            (p, p, hash_password(password), role, now_str()))
    return {"ok": True, "phone": p}


def get_user_by_phone(phone: str) -> dict | None:
    p = str(phone or "").strip()
    with _conn() as con:
        row = con.execute("SELECT * FROM users WHERE phone=?", (p,)).fetchone()
        if row is None:  # 老账号尚未绑定手机号时的兜底
            row = con.execute("SELECT * FROM users WHERE username=? AND phone=''", (p,)).fetchone()
    return _public(row)


def bind_phone(user_id: int, phone: str) -> dict:
    """给历史账号补绑手机号（迁移用），同时把 username 统一成手机号。"""
    p = str(phone or "").strip()
    if not validate_phone(p):
        raise ValueError("手机号格式不正确（11 位，1 开头）")
    with _conn() as con:
        row = con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if row is None:
            raise ValueError("用户不存在")
        if con.execute("SELECT 1 FROM users WHERE phone=? AND id<>?", (p, user_id)).fetchone():
            raise ValueError("手机号已被其它用户使用")
        con.execute("UPDATE users SET phone=?, username=? WHERE id=?", (p, p, user_id))
    return {"ok": True, "phone": p}


def authenticate(phone: str, password: str) -> dict | None:
    p = str(phone or "").strip()
    with _conn() as con:
        row = con.execute("SELECT * FROM users WHERE phone=?", (p,)).fetchone()
        if row is None:
            row = con.execute("SELECT * FROM users WHERE username=? AND phone=''", (p,)).fetchone()
    if row is None or row["status"] != "active":
        return None
    if not verify_password(password, row["password_hash"]):
        return None
    return _public(row)


def get_user(user_id: int) -> dict | None:
    with _conn() as con:
        return _public(con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone())


def list_users() -> list[dict]:
    with _conn() as con:
        return [_public(r) for r in con.execute("SELECT * FROM users ORDER BY id").fetchall()]


def user_count() -> int:
    with _conn() as con:
        return con.execute("SELECT COUNT(*) FROM users").fetchone()[0]


# ---------------- 登录失败锁定 ----------------

def login_locked_seconds(phone: str) -> int:
    """还需锁定多少秒；0 表示未锁。锁到期自动清零失败计数。"""
    p = str(phone or "").strip()
    with _conn() as con:
        row = con.execute("SELECT fail_count,locked_until FROM login_attempts WHERE phone=?",
                          (p,)).fetchone()
        if not row:
            return 0
        if row["locked_until"]:
            left = (datetime.fromisoformat(row["locked_until"]) - datetime.now()).total_seconds()
            if left > 0:
                return int(left) + 1
            con.execute("UPDATE login_attempts SET fail_count=0,locked_until=NULL WHERE phone=?",
                        (p,))
        return 0


def login_fail(phone: str) -> int:
    """记一次失败，返回连续失败次数；达到上限时锁定并返回 -1。"""
    p = str(phone or "").strip()
    with _conn() as con:
        row = con.execute("SELECT fail_count,locked_until FROM login_attempts WHERE phone=?",
                          (p,)).fetchone()
        if row and row["locked_until"] and \
                datetime.fromisoformat(row["locked_until"]) <= datetime.now():
            row = None
            con.execute("UPDATE login_attempts SET fail_count=0,locked_until=NULL WHERE phone=?",
                        (p,))
        fails = (row["fail_count"] if row else 0) + 1
        if fails >= LOGIN_MAX_FAILS:
            until = (datetime.now() + timedelta(minutes=LOGIN_LOCK_MINUTES)).isoformat()
            con.execute("""INSERT INTO login_attempts(phone,fail_count,locked_until) VALUES(?,?,?)
                           ON CONFLICT(phone) DO UPDATE SET fail_count=excluded.fail_count,
                           locked_until=excluded.locked_until""", (p, fails, until))
            return -1
        con.execute("""INSERT INTO login_attempts(phone,fail_count,locked_until) VALUES(?,?,NULL)
                       ON CONFLICT(phone) DO UPDATE SET fail_count=excluded.fail_count,
                       locked_until=NULL""", (p, fails))
        return fails


def login_success(phone: str) -> None:
    with _conn() as con:
        con.execute("DELETE FROM login_attempts WHERE phone=?", (str(phone or "").strip(),))


# ---------------- 短信验证码（数据层） ----------------

def save_sms_code(phone: str, purpose: str, code: str, when: datetime, ttl: int) -> None:
    exp = (when + timedelta(seconds=ttl)).strftime("%Y-%m-%d %H:%M:%S")
    with _conn() as con:
        con.execute("INSERT INTO sms_codes(phone,purpose,code,created_at,expires_at) VALUES(?,?,?,?,?)",
                    (phone, purpose, code, when.strftime("%Y-%m-%d %H:%M:%S"), exp))


def sms_recently_sent(phone: str, when: datetime, seconds: int) -> bool:
    since = (when - timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S")
    with _conn() as con:
        return con.execute("SELECT 1 FROM sms_codes WHERE phone=? AND created_at>? LIMIT 1",
                           (phone, since)).fetchone() is not None


def sms_sent_today(phone: str, when: datetime) -> int:
    day = when.strftime("%Y-%m-%d")
    with _conn() as con:
        return con.execute("SELECT COUNT(*) FROM sms_codes WHERE phone=? AND created_at LIKE ?",
                           (phone, f"{day}%")).fetchone()[0]


def get_active_sms_code(phone: str, purpose: str) -> dict | None:
    """取该手机号 + 用途下最新的未使用验证码：注册的码不能拿去重置密码。"""
    with _conn() as con:
        row = con.execute("SELECT * FROM sms_codes WHERE phone=? AND purpose=? AND used=0 "
                          "ORDER BY id DESC LIMIT 1", (phone, purpose)).fetchone()
        return dict(row) if row else None


def last_sms_code(phone: str, purpose: str) -> dict | None:
    """最近一条（含已用/过期），用于区分「已失效」和「已过期」。"""
    with _conn() as con:
        row = con.execute("SELECT * FROM sms_codes WHERE phone=? AND purpose=? ORDER BY id DESC LIMIT 1",
                          (phone, purpose)).fetchone()
        return dict(row) if row else None


def bump_sms_fail(code_id: int) -> None:
    with _conn() as con:
        con.execute("UPDATE sms_codes SET fail_count=fail_count+1 WHERE id=?", (code_id,))


def mark_sms_used(code_id: int) -> None:
    with _conn() as con:
        con.execute("UPDATE sms_codes SET used=1 WHERE id=?", (code_id,))


# ---------------- 会话 ----------------

def create_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _conn() as con:
        con.execute("INSERT INTO sessions(token,user_id,created_at,expires_at) VALUES(?,?,?,?)",
                    (token, user_id, now, now + _SESSION_TTL))
    return token


def get_session(token: str) -> dict | None:
    if not token:
        return None
    with _conn() as con:
        row = con.execute(
            "SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id "
            "WHERE s.token=? AND s.expires_at>? AND u.status='active'",
            (token, time.time())).fetchone()
    return _public(row)


def verify_user_password(user_id: int, password: str) -> bool:
    """二次确认：校验指定用户的密码是否正确（不暴露哈希到接口层）。"""
    with _conn() as con:
        row = con.execute("SELECT password_hash FROM users WHERE id=?", (user_id,)).fetchone()
    return bool(row and verify_password(password, row["password_hash"]))


def touch_login(user_id: int) -> None:
    with _conn() as con:
        con.execute("UPDATE users SET last_login_at=? WHERE id=?", (now_str(), user_id))


def delete_session(token: str) -> None:
    with _conn() as con:
        con.execute("DELETE FROM sessions WHERE token=?", (token,))


def _drop_sessions(user_id: int) -> None:
    with _conn() as con:
        con.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))


def purge_expired_sessions() -> None:
    with _conn() as con:
        con.execute("DELETE FROM sessions WHERE expires_at<=?", (time.time(),))


# ---------------- 改密 / 重置密码 / 管理员重置 ----------------

def _set_password(phone: str, new_password: str) -> dict:
    err = validate_password(new_password)
    if err:
        return {"ok": False, "message": err}
    with _conn() as con:
        row = con.execute("SELECT id,status FROM users WHERE phone=?", (phone,)).fetchone()
        if row is None:
            row = con.execute("SELECT id,status FROM users WHERE username=? AND phone=''",
                              (phone,)).fetchone()
        if row is None:
            return {"ok": False, "message": "用户不存在"}
        if row["status"] != "active":
            return {"ok": False, "message": "账号已停用"}
        con.execute("UPDATE users SET password_hash=? WHERE id=?",
                    (hash_password(new_password), row["id"]))
    _drop_sessions(row["id"])     # 改密后所有设备立即下线
    return {"ok": True, "message": "密码已重置，请用新密码登录"}


def change_password(user_id: int, old: str, new: str) -> dict:
    with _conn() as con:
        row = con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if row is None or not verify_password(old, row["password_hash"]):
        return {"ok": False, "message": "原密码不正确"}
    err = validate_password(new)
    if err:
        return {"ok": False, "message": err}
    with _conn() as con:
        con.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(new), user_id))
    _drop_sessions(user_id)
    return {"ok": True, "message": "密码已修改，请重新登录"}


def forgot_reset(phone: str, new_password: str) -> dict:
    """验证码已在接口层验过（用完即焚）；这里只负责改密。"""
    return _set_password(phone, new_password)


def admin_reset(user_id: int, new_password: str) -> dict:
    err = validate_password(new_password)
    if err:
        return {"ok": False, "message": err}
    with _conn() as con:
        row = con.execute("SELECT phone,username FROM users WHERE id=?", (user_id,)).fetchone()
    if row is None:
        return {"ok": False, "message": "用户不存在"}
    res = _set_password(row["phone"] or row["username"], new_password)
    if res["ok"]:
        res["message"] = f"已重置 {row['phone'] or row['username']} 的密码"
    return res


def set_status(user_id: int, status: str) -> dict:
    if status not in ("active", "disabled"):
        return {"ok": False, "message": "状态只能是 active / disabled"}
    with _conn() as con:
        row = con.execute("SELECT phone,username FROM users WHERE id=?", (user_id,)).fetchone()
        if row is None:
            return {"ok": False, "message": "用户不存在"}
        who = row["phone"] or row["username"]
        con.execute("UPDATE users SET status=? WHERE id=?", (status, user_id))
    if status == "disabled":
        _drop_sessions(user_id)
    return {"ok": True, "message": f"{who} 已{'启用' if status=='active' else '停用'}"}


# ---------------- 审计日志 ----------------

def log_action(actor: str, action: str, target: str = "", detail: str = "",
               ip: str = "", status: str = "ok") -> None:
    with _conn() as con:
        con.execute(
            "INSERT INTO audit_logs(ts,actor,action,target,detail,ip,status) VALUES(?,?,?,?,?,?,?)",
            (now_str(), str(actor or ""), str(action or ""), str(target or ""),
             str(detail or ""), str(ip or ""), str(status or "ok")))


def list_logs(limit: int = 200) -> list[dict]:
    limit = max(1, min(int(limit or 200), 1000))
    with _conn() as con:
        rows = con.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


init_db()
