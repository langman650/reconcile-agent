#!/usr/bin/env bash
# 每日收款差异对账定时任务：每天定点自动生成 1000+1000 条数据并对账出差异表。
#
# 用法：
#   1) 手动跑一次：   bash deploy/daily_reconcile.sh
#   2) 挂 cron 每天定点（例如每天 06:00）：
#        0 6 * * *  bash /opt/<部署目录>/deploy/daily_reconcile.sh >> /var/log/daily_reconcile.log 2>&1
#
# 说明：
#   - 用绝对路径、独立 venv，不依赖交互 shell。
#   - 退出码 0=全平 1=有差异（cron 可据此告警） 2=出错。
set -euo pipefail

# 部署目录：从环境变量读，未设则退回脚本所在目录的上一级（源码仓库根）
APP_DIR="${RECONCILE_APP_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
PYTHON="${PYTHON:-$APP_DIR/venv/bin/python}"
# 无独立 venv 时退回系统 python3
[ -x "$PYTHON" ] || PYTHON=python3

cd "$APP_DIR"
echo "=== 每日收款对账 $(date '+%Y-%m-%d %H:%M:%S') ==="
"$PYTHON" reconcile_daily.py --date "$(date '+%Y-%m-%d')"
code=$?
echo "退出码：$code"
exit $code
