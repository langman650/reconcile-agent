"""写操作护栏验收：护栏本身必须有测试，不能只靠自觉。

五条硬测试（全过输出 PASS，任一失败退出码 1）：
  T1 幂等       同一 op_id 重复执行，第二次不重复生效（订单表行数不变）
  T2 审批隔离   MCP tools/list 里没有 approve/execute 类工具——AI 物理上无法自批
  T3 并发防护   审批期间库存被并发改动，执行必须拒绝且操作单作废
  T4 回滚一致性 回滚后订单表内容与执行前逐字节一致
  T5 过期       pending 超 24h 自动过期，不可再批

注意：测试会向 biz_data.db 的 pending_ops/ops_log 写测试记录，orders 表测试数据
全部回滚清理，不影响业务数据。
"""
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import ops_store  # noqa: E402

passed = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        print(f"FAIL  {name}  {detail}")
        sys.exit(1)
    passed.append(name)
    print(f"PASS  {name}  {detail}")


def orders_snapshot() -> list[tuple]:
    with sqlite3.connect(ops_store.DB_PATH) as c:
        return list(c.execute("SELECT order_no, customer, material, qty_kg, unit_price, "
                              "order_date FROM orders ORDER BY order_no"))


def inventory_snapshot() -> list[tuple]:
    """库存快照：qty_kg + last_moved，回滚后须与执行前一致（发货扣库存闭环 B6）。"""
    with sqlite3.connect(ops_store.DB_PATH) as c:
        return list(c.execute("SELECT code, qty_kg, last_moved FROM inventory "
                              "ORDER BY code"))


def full_cycle(customer="C001", material="0.15裸铜线", qty=500, price=1.8):
    r = ops_store.propose_order(customer, material, qty, price,
                                "verify_ops 测试：按样例历史订单单价")
    assert r["ok"], r
    a = ops_store.approve(r["op_id"])
    assert a["ok"], a
    return r["op_id"]


# ---- T1 幂等：重复执行不重复生效 ----
before = orders_snapshot()
inv_before = inventory_snapshot()
op1 = full_cycle()
e1 = ops_store.execute(op1)
check("T1a 执行成功", e1["ok"], e1["message"])
n_after_first = len(orders_snapshot())
e2 = ops_store.execute(op1)
check("T1b 幂等拒绝", e2["ok"] and "幂等" in e2["message"] and
      len(orders_snapshot()) == n_after_first,
      f"第二次执行: {e2['message']}；订单数 {n_after_first} 不变")
# T1 顺带验：执行确实扣了库存（发货=出库，500kg 的 full_cycle）
check("T1c 执行扣库存", inventory_snapshot() != inv_before,
      "执行后库存已变化（出库）")

# ---- T4 回滚一致性（先做，顺便清掉 T1 的订单） ----
rb = ops_store.rollback(op1)
check("T4a 回滚成功", rb["ok"], rb["message"])
check("T4b 回滚后订单表与执行前逐字节一致", orders_snapshot() == before,
      f"{len(before)} 行原样")
check("T4c 回滚后库存表与执行前逐字节一致", inventory_snapshot() == inv_before,
      "库存 qty/last_moved 已回补")
# T1/T4 的测试操作单清理：状态已终态，留痕即可（ops_log 是审计，不删）

# ---- T2 审批隔离：MCP 不暴露审批/执行工具 ----
import mcp_server  # noqa: E402
names = {t["name"] for t in mcp_server.TOOLS}
check("T2 MCP 无审批/执行工具", not (names & {"approve", "execute", "rollback", "reject"}),
      f"tools = {sorted(names)}；写入口仅 propose_write")
r = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "approve", "arguments": {}}})
check("T2b AI 调 approve 直接 -32602", r.get("error", {}).get("code") == -32602,
      r.get("error", {}).get("message", ""))

# ---- T3 并发防护：审批期间库存被改，执行拒绝 ----
op2 = full_cycle(qty=100)
with sqlite3.connect(ops_store.DB_PATH) as c:
    c.execute("UPDATE inventory SET qty_kg = qty_kg - 50 WHERE code = '81015001'")
ex = ops_store.execute(op2)
check("T3a 并发改动后执行拒绝", not ex["ok"] and "库存已变动" in ex["message"], ex["message"])
with sqlite3.connect(ops_store.DB_PATH) as c:
    st = c.execute("SELECT status, note FROM pending_ops WHERE op_id = ?", (op2,)).fetchone()
check("T3b 操作单作废", st[0] == "expired" and "重新提案" in (st[1] or ""), f"status={st[0]}")
with sqlite3.connect(ops_store.DB_PATH) as c:   # 恢复库存，还现场
    c.execute("UPDATE inventory SET qty_kg = qty_kg + 50 WHERE code = '81015001'")
check("T3c 库存恢复", len(orders_snapshot()) == len(before) and
      inventory_snapshot() == inv_before, "无订单残留、库存已恢复")

# ---- T5 过期：pending 超 24h 不可再批 ----
op3 = ops_store.propose_order("C001", "0.15裸铜线", 50, 1.8, "verify_ops 过期测试")
assert op3["ok"], op3
old = (datetime.now() - timedelta(hours=25)).isoformat(timespec="seconds")
with sqlite3.connect(ops_store.DB_PATH) as c:
    c.execute("UPDATE pending_ops SET created_at = ? WHERE op_id = ?", (old, op3["op_id"]))
ap = ops_store.approve(op3["op_id"])
check("T5 过期不可批", not ap["ok"] and "过期" in ap["message"], ap["message"])

# ---- 附加：缺字段拒单并列缺口 ----
r = ops_store.propose_order("C001", "0.15裸铜线", 100, None, "")
check("T6 缺单价拒单并列缺口", not r["ok"] and any("单价" in m for m in r["missing"]),
      str(r["missing"]))

print(f"\n{len(passed)} 项全部通过：幂等 / 审批隔离 / 并发防护 / 回滚一致性 / 24h 过期 / 缺字段拒单")
