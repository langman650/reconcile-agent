"""初始化 / 迁移管理员账号（手机号即账号）。

用法：
    python init_admin.py --phone 13800138000                 # 生成随机密码并打印
    python init_admin.py --phone 13800138000 --password 'Abcd1234'  # 指定密码
    python init_admin.py --phone 13800138000                 # 老 admin 账号补绑手机号（密码不变）

首次部署后运行一次；老库迁移时只补手机号，不重置已有密码和审计日志。
登录时用手机号，不再用 admin 这个用户名。
"""
from __future__ import annotations

import argparse
import os
import secrets
import string

import user_store as us


def _random_password() -> str:
    alphabet = string.ascii_letters + string.digits
    while True:
        p = "".join(secrets.choice(alphabet) for _ in range(14))
        if us.validate_password(p) is None:
            return p


def main() -> None:
    ap = argparse.ArgumentParser(description="初始化 reconcile-agent 管理员")
    ap.add_argument("--phone", default=os.environ.get("RA_ADMIN_PHONE", ""),
                    help="管理员手机号（11 位，1 开头）")
    ap.add_argument("--password", default="", help="初始密码（至少 8 位，含字母和数字）")
    args = ap.parse_args()

    admins = [u for u in us.list_users() if u["role"] == "admin"]
    if admins:
        admin = admins[0]
        if not args.phone:
            print("已存在管理员：" + ", ".join(u["phone"] or u["username"] for u in admins))
            print("如需改绑手机号，请加 --phone；如需重置密码，请用现有管理员登录后到「用户管理」操作。")
            return
        if admin["phone"] == args.phone:
            print("管理员手机号已是 " + args.phone + "，无需改动。")
            return
        try:
            res = us.bind_phone(admin["id"], args.phone)
        except ValueError as exc:
            raise SystemExit(f"绑定失败：{exc}")
        print(f"管理员已改绑手机号：{res['phone']}（原密码不变）")
        return

    if not args.phone:
        raise SystemExit("请提供 --phone（管理员手机号），例如：python init_admin.py --phone 13800138000")
    password = args.password or _random_password()
    try:
        res = us.create_user(args.phone, password, role="admin")
    except ValueError as exc:
        raise SystemExit(f"创建失败：{exc}")
    print(f"管理员已创建：{res['phone']}")
    print(f"初始密码：{password}")
    print("请登录后立即修改密码。忘记密码时用该手机号接收短信验证码重置。")


if __name__ == "__main__":
    main()
