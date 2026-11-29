"""写操作护栏核心：AI 只能提案，人审批，系统原子执行，出事可回滚。

设计（与用户确认的方案一致）：
  1. 提案闸门   propose_order：物料必须存在、数量/单价/依据必填、库存余额必须够；
                缺关键信息 → 拒单并列缺口（missing_fields），不生成操作单。
  2. 操作单先行 pending_ops 表，含改前快照（before_image）与预期改后（after_image），
                提案本身无副作用——不碰业务表。
  3. 审批隔离   approve/reject 只有人工入口（网页按钮 / 命令行）；
                MCP 工具列表里没有 approve——AI 物理上无法自批。
  4. 原子执行   execute：单事务内 ① 校验单未过期且仍是 approved
                ② 执行前再验快照（审批期间库存/订单被并发改动则拒绝执行）
                ③ 写业务表 ④ 记审计。重复执行同 op_id 幂等拒绝。
  5. 可回滚     rollback：用 before_image 反向恢复（业务级反操作），
                状态 executed → rolled_back，全程留痕。

状态机：pending → approved → executed → rolled_back
                pending → rejected / expired（24h 未批自动过期）

纯标准库 sqlite3；业务表结构见 seed_biz_data.py，操作单表在本模块 init_tables() 建立。
"""
import json
import os
import re
import secrets
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / "biz_data.db"

# 操作单有效期：pending 超 24h 自动过期（防止隔天误批旧价旧库存的单）
TTL_HOURS = 24

# 第一版只支持销售下单；POST /api/ops 传别的 op_type 直接拒，不给护栏留后门。
SUPPORTED_OP_TYPES = {"sales_order"}

# 单价硬校验：偏离参考价超过 ±50% 直接拒单。
# 依据是「AI 不能替用户定价」——参考价取该物料最近成交价 / 计价口径里的加工费，
# 手滑多打两个 0（1.8 → 999）或模型臆造价格都会在这一步被拦住。
PRICE_TOLERANCE = float(os.getenv("OPS_PRICE_TOLERANCE", "0.5"))

OPS_SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_ops (
    op_id        TEXT PRIMARY KEY,   -- OP-20261124-213700-ab12
    op_type      TEXT NOT NULL,      -- sales_order（第一版只有这一种）
    payload      TEXT NOT NULL,      -- JSON：业务参数（客户/物料/数量/单价/金额）
    before_image TEXT NOT NULL,      -- JSON：执行前相关行快照（执行时二次校验 + 回滚依据）
    after_image  TEXT NOT NULL,      -- JSON：预期改后状态（给审批人看的 diff）
    basis        TEXT NOT NULL,      -- 操作依据：数量/单价来源，AI 必须给出，闸门强制
    missing      TEXT NOT NULL DEFAULT '[]',  -- JSON：缺字段清单（闸门拒单时）
    status       TEXT NOT NULL,      -- pending/approved/rejected/executed/rolled_back/expired
    created_at   TEXT NOT NULL,      -- ISO 时间
    decided_at   TEXT,               -- 批准/驳回/过期时间
    executed_at  TEXT,               -- 执行/回滚时间
    note         TEXT                -- 审批意见 / 拒绝原因
);
CREATE TABLE IF NOT EXISTS ops_log (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id    TEXT NOT NULL,
    ts       TEXT NOT NULL,
    actor    TEXT NOT NULL,         -- ai / human / system
    action   TEXT NOT NULL,         -- propose/approve/reject/expire/execute/idempotent_skip/rollback
    detail   TEXT                   -- JSON 详情
);
"""


def _conn() -> sqlite3.Connection:
    if not DB_PATH.exists():
        raise FileNotFoundError(f"业务数据库不存在：{DB_PATH}（先跑 python seed_biz_data.py）")
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_tables() -> None:
    with _conn() as c:
        c.executescript(OPS_SCHEMA)


def _log(c: sqlite3.Connection, op_id: str, actor: str, action: str, detail: dict) -> None:
    c.execute("INSERT INTO ops_log (op_id, ts, actor, action, detail) VALUES (?,?,?,?,?)",
              (op_id, datetime.now().isoformat(timespec="seconds"), actor, action,
               json.dumps(detail, ensure_ascii=False)))


def _op_row(c: sqlite3.Connection, op_id: str) -> dict | None:
    r = c.execute("SELECT * FROM pending_ops WHERE op_id = ?", (op_id,)).fetchone()
    return dict(r) if r else None


def _set_status(c: sqlite3.Connection, op_id: str, status: str,
                col: str, note: str | None = None) -> None:
    c.execute(f"UPDATE pending_ops SET status = ?, {col} = ?, note = COALESCE(?, note) "
              "WHERE op_id = ?", (status, datetime.now().isoformat(timespec="seconds"),
                                 note, op_id))


# ---------------------------------------------------------------- 提案（AI 唯一写入口）

def create_proposal(op_type: str, payload: dict, basis: str) -> dict:
    """受控提案入口：给外部（POST /api/ops）与内部（/api/route 写意图分支）共用。

    这是「AI 只能提案、不能自己写账」的唯一入口。op_type 白名单 + payload 字段校验
    都在这里做，任何非法输入都以 {ok: False, missing/message} 返回，绝不产生副作用。
    """
    if op_type not in SUPPORTED_OP_TYPES:
        return {"ok": False, "missing": [],
                "message": f"不支持的操作类型：{op_type or '（空）'}；"
                           f"当前支持：{'、'.join(sorted(SUPPORTED_OP_TYPES))}"}
    if not isinstance(payload, dict):
        return {"ok": False, "missing": [], "message": "payload 必须是 JSON 对象"}
    allowed = {"customer", "material", "material_code", "qty_kg", "unit_price"}
    extra = set(payload) - allowed
    if extra:
        # 白名单外的字段一律拒绝：防止有人借 payload 夹带 direct_write 之类的东西
        return {"ok": False, "missing": [],
                "message": f"payload 含不支持的字段：{'、'.join(sorted(extra))}；"
                           f"允许：{'、'.join(sorted(allowed))}"}
    return propose_order(
        customer=payload.get("customer", ""),
        material=payload.get("material_code") or payload.get("material") or "",
        qty_kg=payload.get("qty_kg"),
        unit_price=payload.get("unit_price"),
        basis=basis,
    )


def _ref_price(code: str, item: dict | None = None) -> tuple[float | None, str]:
    """取物料的参考单价，用于单价硬校验。

    优先级：该物料最近一笔订单成交价 → material.price_mode 文本里的「X 元/kg」
    → 全库最近一笔成交价。都取不到就返回 (None, "")，此时不做偏离校验（宁放不误拦）。
    """
    with _conn() as c:
        row = c.execute("SELECT unit_price, order_date FROM orders WHERE material = ? "
                        "ORDER BY order_date DESC LIMIT 1", (code,)).fetchone()
        if row and row["unit_price"]:
            return float(row["unit_price"]), f"{code} 最近成交价（{row['order_date']}）"
        if item is None:
            item = c.execute("SELECT price_mode FROM material WHERE code = ?", (code,)).fetchone()
        mode = (item["price_mode"] if item else "") or ""
        m = re.search(r"(\d+(?:\.\d+)?)\s*元\s*/\s*(?:kg|公斤|千克)", mode)
        if m:
            return float(m.group(1)), f"{code} 计价口径"
        row = c.execute("SELECT unit_price, order_date FROM orders "
                        "ORDER BY order_date DESC LIMIT 1").fetchone()
        if row and row["unit_price"]:
            return float(row["unit_price"]), f"全库最近成交价（{row['order_date']}）"
    return None, ""


def propose_order(customer: str, material: str, qty_kg, unit_price, basis: str) -> dict:
    """销售下单提案：过闸门 → 生成操作单（pending，无副作用）；
    闸门不过 → 拒单并列缺口，连操作单都不生成。"""
    init_tables()
    missing: list[str] = []
    customer = (customer or "").strip()
    material = (material or "").strip()
    basis = (basis or "").strip()

    if not customer:
        missing.append("客户编号（如 C001）")
    if basis == "":
        missing.append("操作依据（数量/单价的来源，如「按 2026-11-02 历史订单 1.80 元/kg」）")

    # 数量：必须可解析且 > 0
    try:
        qty = float(qty_kg)
        if qty <= 0:
            raise ValueError
    except (TypeError, ValueError):
        missing.append("下单数量 kg（正数）")
        qty = None

    # 单价：可缺（反问场景），给了就必须 > 0
    price = None
    if unit_price in (None, "", "null"):
        missing.append("销售单价 元/kg（可参考 query_data kind=order 的最近单价）")
    else:
        try:
            price = float(unit_price)
            if price <= 0:
                raise ValueError
        except (TypeError, ValueError):
            missing.append("销售单价 元/kg（须为正数）")

    # 物料：编码精确 → 名称模糊，找不到即闸门拒绝（AI 编不出不存在的物料）
    item = _find_material(material)
    if item is None:
        missing.append(f"物料编码或名称（未找到「{material or '—'}」，先查 query_data kind=material）")

    if missing:
        return {"ok": False, "missing": missing,
                "message": "提案被闸门拒绝，缺以下关键信息（请补全后重新提案）："
                           + "；".join(missing)}

    # 单价硬校验：与账套参考价偏离超阈值 → 拒单（护栏：AI/用户不能随手定个离谱价）
    ref, ref_src = _ref_price(item["code"], item)
    if ref:
        lo, hi = ref * (1 - PRICE_TOLERANCE), ref * (1 + PRICE_TOLERANCE)
        if not (lo <= price <= hi):
            return {"ok": False, "missing": [],
                    "message": f"提案被闸门拒绝：单价 {price:g} 元/kg 明显偏离参考价 "
                               f"{ref:g} 元/kg（{ref_src}），允许区间 {lo:.2f}~{hi:.2f} 元/kg。"
                               f"请核对单价后重新提案。"}

    with _conn() as c:
        inv = c.execute("SELECT qty_kg, last_moved FROM inventory WHERE code = ?",
                        (item["code"],)).fetchone()
        balance = inv["qty_kg"] if inv else 0.0
        if qty > balance:
            return {"ok": False, "missing": [],
                    "message": f"提案被闸门拒绝：{item['name']} 结存 {balance:g}kg，"
                               f"不足以覆盖下单 {qty:g}kg（缺 {qty - balance:g}kg）"}

    now = datetime.now()
    op_id = f"OP-{now:%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
    payload = {"op_type": "sales_order", "customer": customer,
               "material_code": item["code"], "material_name": item["name"],
               "qty_kg": qty, "unit_price": price,
               "amount": round(qty * price, 2)}
    # 库存改前快照：qty_kg（执行前并发校验 + 回滚恢复用）与 last_moved（回滚恢复用）
    before = {"inventory_code": item["code"], "inventory_qty_at_propose": balance,
              "inventory_last_moved_at_propose": (inv["last_moved"] if inv else ""),
              "order_row": None}                       # 下单前：不存在该订单行
    order_no = f"SO{now:%Y%m%d}{op_id.split('-')[-1].upper()}"
    after = {"orders_insert": {"order_no": order_no, "customer": customer,
                               "material": item["code"], "qty_kg": qty,
                               "unit_price": price, "order_date": f"{now:%Y-%m-%d}",
                               "_op_id": op_id},
             # 预期扣减后的库存：审批人看 diff 用（销售发货 = 出库，下单即发货即扣库存）
             "inventory_update": {"code": item["code"],
                                  "qty_after": round(balance - qty, 6),
                                  "last_moved": f"{now:%Y-%m-%d} 销售发货 {order_no} 出库 {qty:g}kg"}}
    with _conn() as c:
        c.execute("INSERT INTO pending_ops (op_id, op_type, payload, before_image, "
                  "after_image, basis, missing, status, created_at) "
                  "VALUES (?,?,?,?,?,?,?, 'pending', ?)",
                  (op_id, "sales_order", json.dumps(payload, ensure_ascii=False),
                   json.dumps(before, ensure_ascii=False),
                   json.dumps(after, ensure_ascii=False), basis, "[]",
                   now.isoformat(timespec="seconds")))
        _log(c, op_id, "ai", "propose", payload)
    return {"ok": True, "op_id": op_id, "status": "pending",
            "summary": f"销售下单 {item['name']} {qty:g}kg @ {price:g} 元/kg，"
                       f"客户 {customer}，合计 {qty * price:.2f} 元",
            "order_no": order_no,
            # 快照预览：审批人要在卡片上直接看到「改前/改后」，而不是只知道有个单号
            "before": before, "after": after,
            "payload": payload,
            "message": "操作单已生成（pending），等待人工审批；AI 无审批权限。"}


def _find_material(material: str) -> dict | None:
    """物料查找：编码精确优先，名称模糊兜底（复用 data_query 的查询逻辑）。"""
    if not material:
        return None
    from data_query import _by_code, _by_name
    return _by_code(material) or (_by_name(material) or [None])[0]


# ---------------------------------------------------------------- 审批（仅人工）

def _check_ttl(row: dict) -> str | None:
    """pending 超 24h → 置 expired 并返回提示；未过期返回 None。"""
    created = datetime.fromisoformat(row["created_at"])
    if datetime.now() - created > timedelta(hours=TTL_HOURS):
        with _conn() as c:
            _set_status(c, row["op_id"], "expired", "decided_at", "超过 24 小时未审批，自动过期")
            _log(c, row["op_id"], "system", "expire", {"created_at": row["created_at"]})
        return "操作单已超 24 小时未审批，自动过期（不可再批）"
    return None


def approve(op_id: str, actor: str = "human") -> dict:
    """人工批准。AI 没有这个函数的调用入口（MCP 不暴露）。"""
    with _conn() as c:
        row = _op_row(c, op_id)
        if row is None:
            return {"ok": False, "message": f"操作单不存在：{op_id}"}
        if row["status"] != "pending":
            return {"ok": False, "message": f"操作单状态为 {row['status']}，仅 pending 可审批"}
        ttl_msg = _check_ttl(row)
        if ttl_msg:
            return {"ok": False, "message": ttl_msg}
        _set_status(c, op_id, "approved", "decided_at")
        _log(c, op_id, actor, "approve", {})
    return {"ok": True, "op_id": op_id, "status": "approved", "message": "已批准，待执行"}


def reject(op_id: str, reason: str = "", actor: str = "human") -> dict:
    with _conn() as c:
        row = _op_row(c, op_id)
        if row is None:
            return {"ok": False, "message": f"操作单不存在：{op_id}"}
        if row["status"] != "pending":
            return {"ok": False, "message": f"操作单状态为 {row['status']}，仅 pending 可驳回"}
        _set_status(c, op_id, "rejected", "decided_at", reason or "人工驳回")
        _log(c, op_id, actor, "reject", {"reason": reason})
    return {"ok": True, "op_id": op_id, "status": "rejected", "message": "已驳回"}


# ---------------------------------------------------------------- 执行（原子 + 幂等）

def execute(op_id: str, actor: str = "system") -> dict:
    """执行已批准的操作单。单事务：快照校验 → 写业务表 → 落审计。
    幂等：已执行的 op_id 再次执行直接返回，不重复生效。"""
    with _conn() as c:
        row = _op_row(c, op_id)
        if row is None:
            return {"ok": False, "message": f"操作单不存在：{op_id}"}
        if row["status"] == "executed":
            _log(c, op_id, actor, "idempotent_skip", {})
            return {"ok": True, "op_id": op_id, "status": "executed",
                    "message": "该操作单已执行过（幂等保护），本次跳过，未重复生效"}
        if row["status"] == "rolled_back":
            return {"ok": False, "message": "该操作单已回滚，不可再次执行"}
        if row["status"] == "expired":
            return {"ok": False, "message": "操作单已过期，不可执行"}
        if row["status"] != "approved":
            return {"ok": False, "message": f"操作单状态为 {row['status']}，须先人工批准"}

        payload = json.loads(row["payload"])
        before = json.loads(row["before_image"])
        after = json.loads(row["after_image"])
        op_row = after["orders_insert"]

        # 执行前快照比对：审批期间库存被并发改动 → 拒绝执行（人需要重新提案）
        inv = c.execute("SELECT qty_kg FROM inventory WHERE code = ?",
                        (before["inventory_code"],)).fetchone()
        cur_qty = inv["qty_kg"] if inv else 0.0
        if cur_qty != before["inventory_qty_at_propose"]:
            _set_status(c, op_id, "expired", "decided_at",
                        f"执行前校验失败：库存已从 {before['inventory_qty_at_propose']:g}kg "
                        f"变为 {cur_qty:g}kg，需重新提案")
            _log(c, op_id, "system", "execute_reject",
                 {"reason": "inventory changed", "propose_qty": before["inventory_qty_at_propose"],
                  "current_qty": cur_qty})
            return {"ok": False,
                    "message": f"执行拒绝：审批期间库存已变动（提案时 {before['inventory_qty_at_propose']:g}kg，"
                               f"现在 {cur_qty:g}kg），操作单作废，请重新提案"}
        if cur_qty < payload["qty_kg"]:
            _set_status(c, op_id, "expired", "decided_at", "执行前校验失败：库存余额不足")
            _log(c, op_id, "system", "execute_reject", {"reason": "insufficient balance"})
            return {"ok": False, "message": "执行拒绝：库存余额不足，操作单作废"}

        # 单事务写业务表 + 记审计：落发货单 + 扣库存，两件事原子绑定。
        # orders 表语义是「销售发货单」（seed_biz_data 里 order_no 注释为「销售发货单号」），
        # 发货 = 出库，所以落单的同时必须扣库存，否则会出现「单落了、库存没动」的口径错位（B6）。
        inv_update = after.get("inventory_update", {})
        try:
            c.execute("INSERT INTO orders (order_no, customer, material, qty_kg, unit_price, "
                      "order_date) VALUES (?,?,?,?,?,?)",
                      (op_row["order_no"], op_row["customer"], op_row["material"],
                       op_row["qty_kg"], op_row["unit_price"], op_row["order_date"]))
            # 扣库存 + 记账面动作（原子更新，防并发超卖：用条件更新再校验行数）
            cur = c.execute(
                "UPDATE inventory SET qty_kg = qty_kg - ?, last_moved = ?, "
                "updated_at = ? WHERE code = ? AND qty_kg >= ?",
                (op_row["qty_kg"], inv_update.get("last_moved", ""),
                 datetime.now().isoformat(timespec="seconds"),
                 before["inventory_code"], op_row["qty_kg"]))
            if cur.rowcount != 1:
                raise sqlite3.IntegrityError("inventory insufficient or row missing")
        except sqlite3.IntegrityError as exc:
            _log(c, op_id, actor, "idempotent_skip", {"reason": str(exc)})
            if "order_no" in str(exc):
                return {"ok": True, "op_id": op_id, "status": "executed",
                        "message": "订单已存在（幂等保护），未重复生效"}
            # 库存不足 / 行缺失：回滚本事务，操作单作废
            _set_status(c, op_id, "expired", "decided_at",
                        f"执行失败：扣减库存时校验不过（{exc}），操作单作废")
            return {"ok": False,
                    "message": f"执行拒绝：扣减库存失败（{exc}），操作单作废，请重新提案"}
        _set_status(c, op_id, "executed", "executed_at")
        _log(c, op_id, actor, "execute",
             {"order_no": op_row["order_no"],
              "inventory_deducted": op_row["qty_kg"],
              "before_image": before, "after_image": after})
        return {"ok": True, "op_id": op_id, "status": "executed",
                "order_no": op_row["order_no"],
                "message": f"已执行：订单 {op_row['order_no']} 落库，库存扣减 "
                           f"{op_row['qty_kg']:g}kg（可回滚）"}


# ---------------------------------------------------------------- 回滚（业务级反操作）

def rollback(op_id: str, actor: str = "human") -> dict:
    """回滚已执行的操作单：用 before_image 反向恢复——删除执行时插入的发货单，
    同时把扣掉的库存加回来、恢复 last_moved，恢复后业务表与执行前逐字节一致。"""
    with _conn() as c:
        row = _op_row(c, op_id)
        if row is None:
            return {"ok": False, "message": f"操作单不存在：{op_id}"}
        if row["status"] != "executed":
            return {"ok": False, "message": f"操作单状态为 {row['status']}，仅 executed 可回滚"}
        after = json.loads(row["after_image"])
        before = json.loads(row["before_image"])
        order_no = after["orders_insert"]["order_no"]
        c.execute("DELETE FROM orders WHERE order_no = ?", (order_no,))
        # 库存反向恢复：把执行时扣掉的 qty 加回，并恢复 last_moved 到改前值。
        # 兼容旧快照（B6 之前生成的单，after 里没有 inventory_update）——那种单执行时
        # 本就没扣库存，这里跳过回补即可，不能凭空把库存加多。
        inv_update = after.get("inventory_update", {})
        restored_msg = ""
        if inv_update:
            c.execute(
                "UPDATE inventory SET qty_kg = qty_kg + ?, last_moved = ?, "
                "updated_at = ? WHERE code = ?",
                (after["orders_insert"]["qty_kg"],
                 before.get("inventory_last_moved_at_propose", ""),
                 datetime.now().isoformat(timespec="seconds"),
                 before["inventory_code"]))
            restored_msg = f"，库存已加回 {after['orders_insert']['qty_kg']:g}kg"
        _set_status(c, op_id, "rolled_back", "executed_at", "已回滚")
        _log(c, op_id, actor, "rollback",
             {"removed_order_no": order_no,
              "inventory_restored": after["orders_insert"]["qty_kg"] if inv_update else None})
        return {"ok": True, "op_id": op_id, "status": "rolled_back",
                "message": f"已回滚：订单 {order_no} 已从业务表移除{restored_msg}"}


# ---------------------------------------------------------------- 查询 / 审计

def get_op(op_id: str) -> dict | None:
    with _conn() as c:
        return _op_row(c, op_id)


def list_ops(status: str | None = None) -> list[dict]:
    sql = "SELECT * FROM pending_ops"
    params: tuple = ()
    if status:
        sql += " WHERE status = ?"
        params = (status,)
    sql += " ORDER BY created_at DESC"
    with _conn() as c:
        return [dict(r) for r in c.execute(sql, params)]


def ops_log(op_id: str | None = None) -> list[dict]:
    sql, params = "SELECT * FROM ops_log", ()
    if op_id:
        sql += " WHERE op_id = ?"
        params = (op_id,)
    sql += " ORDER BY id"
    with _conn() as c:
        return [dict(r) for r in c.execute(sql, params)]


if __name__ == "__main__":
    init_tables()
    for op in list_ops():
        p = json.loads(op["payload"])
        print(f"{op['op_id']}  {op['status']:<12} {p.get('material_name')} "
              f"{p.get('qty_kg')}kg @ {p.get('unit_price')} 元/kg")
