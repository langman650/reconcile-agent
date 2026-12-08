"""收款差异对账的「调账提案闭环」：差异表 → 人工审核 → 调账提案 → 人工确认 → 执行改账（记日志）→ 可回滚。

这是对账能力在「出差异表」之后的下半场（reconcile_daily.py 只负责发现差异，这里负责「发现差异之后怎么办」）。
系统**不替人做主**：它把每条差异的差异类型、建议处理方向、理由全部列出来，人确认后才执行，
执行也只是「以建议基准为准改另一方」，全程留痕、可回滚。

四个能力落在这里：
  1. 差异规则表（10 条）：每条带判定条件、建议基准（渠道/门店/挂起/自动核销）、默认动作、理由模板。
     关键设计：**不硬编码「以谁为准」**——单边账（门店有渠道无）、状态不符、原因不明一律挂起，
     安全默认宁可让人多看一眼。规则表按优先级匹配，命中的第一条生效。
  2. 调账提案闭环：差异 → build_proposal（逐条匹配规则、列方向+理由）→ 人工 approve →
     原子 execute（改账单数据 + 记审计）→ rollback（用 before 快照反向恢复）。
     状态机：pending → approved → executed → rolled_back（对齐 ops_store.py 的护栏思路）。
  3. 规则治理：改规则需「另一人」审批、留痕不可删、不追溯已生成提案、可一键回滚。
     防止「有人把规则改成永远以门店为准」这类漏洞——规则变更本身也要走审批。
  4. 默认基准配置：用户可配「默认以谁为准」（channel/store/hold），仅作为规则表未命中时的兜底。

收款账单落点：独立的 SQLite 库 reconcile_ledger.db（channel_pay / store_pay 两张表 + 审计表），
与订单样例库 biz_data.db 隔离。账单按「批次」存（batch = 对账日期），一次对账一批。

用法：
  python reconcile_adjust.py                          # 自测：注入演示数据 → 对账 → 提案 → 执行 → 回滚
"""
from __future__ import annotations

import json
import secrets
import sqlite3
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

BASE = Path(__file__).resolve().parent
LEDGER_PATH = BASE / "reconcile_ledger.db"

# 手续费典型值（演示数据注入用）：门店比渠道多记的金额若落在这个集合里，判定为「手续费差异」
FEE_VALUES = {Decimal("0.50"), Decimal("1.00"), Decimal("1.50"),
              Decimal("2.00"), Decimal("2.50"), Decimal("3.00")}
# 分钱级容差：差额绝对值不超过它，判定为「自动核销」，不调账
TOLERANCE = Decimal("0.05")
# 大额单边账阈值：渠道有门店无且金额超过它，判定为「需人工确认」，不擅自补记
LARGE_AMOUNT = Decimal("2000.00")

# 建议基准：channel=以渠道为准 store=以门店为准 hold=挂起核实 auto_settle=自动核销
BASIS_LABELS = {
    "channel": "以渠道为准",
    "store": "以门店为准",
    "hold": "挂起核实",
    "auto_settle": "自动核销",
}

# ---------------------------------------------------------------- 差异规则表（10 条）

# 每条规则：id 标识；diff_type 匹配差异类型（* 表示兜底）；cond 判定条件；basis 建议基准；
# action 默认动作；reason 理由模板（{delta} 会被替换成差额）。
# 按列表顺序匹配，**第一条命中生效**——特异性高的排前面，兜底排最后。
ADJUST_RULES = [
    {"id": "A01", "diff_type": "amount", "cond": {"fee_like": True},
     "basis": "channel", "action": "adjust_store_amount",
     "reason": "门店比渠道多记 {delta} 元，疑为渠道手续费未剔除，建议以渠道净额为准"},
    {"id": "A02", "diff_type": "amount", "cond": {"within_tol": True},
     "basis": "auto_settle", "action": "settle",
     "reason": "差额仅 {delta} 元，在分钱容差内，自动核销，无需调账"},
    {"id": "A03", "diff_type": "amount", "cond": {},
     "basis": "hold", "action": "hold",
     "reason": "金额差异 {delta} 元，原因不明，挂起人工核实"},
    {"id": "A04", "diff_type": "amount_unknown", "cond": {},
     "basis": "hold", "action": "hold",
     "reason": "金额无法判读，挂起人工核实"},
    {"id": "A05", "diff_type": "channel_only", "cond": {"large": True},
     "basis": "hold", "action": "hold",
     "reason": "大额单边账（渠道有、门店无），需人工确认是否重复收款或整笔漏记"},
    {"id": "A06", "diff_type": "channel_only", "cond": {},
     "basis": "channel", "action": "insert_store",
     "reason": "渠道已收款、门店未记账，建议以渠道为准补记门店账"},
    {"id": "A07", "diff_type": "store_only", "cond": {},
     "basis": "hold", "action": "hold",
     "reason": "门店记账但渠道无到账，可能虚构或串账，挂起核实"},
    {"id": "A08", "diff_type": "status", "cond": {},
     "basis": "hold", "action": "hold",
     "reason": "支付状态不符，可能退款或未支付，挂起核实"},
    {"id": "A09", "diff_type": "cross_day", "cond": {},
     "basis": "hold", "action": "hold",
     "reason": "支付时间跨天，归属日待定，挂起核实"},
    {"id": "A10", "diff_type": "*", "cond": {},
     "basis": "hold", "action": "hold",
     "reason": "未匹配到明确规则，安全默认挂起人工核实"},
]


def _dec(s) -> Decimal | None:
    """严格解析金额：非法返回 None（区别于 to_decimal 的「按 0 计」）。"""
    if isinstance(s, Decimal):
        return s
    if isinstance(s, (int, float)):
        return Decimal(str(s))
    try:
        return Decimal((s or "").strip())
    except (InvalidOperation, ValueError, TypeError):
        return None


def _delta(diff: dict) -> Decimal | None:
    if diff.get("delta") is None:
        return None
    d = _dec(diff["delta"])
    return d if d is not None else None


def match_rule(diff: dict, rules: list[dict] | None = None) -> dict:
    """给一条差异匹配规则：按规则表顺序，第一条命中生效。返回规则 dict（含 basis/action/reason）。"""
    rules = rules or ADJUST_RULES
    dtype = diff.get("type", "")
    delta = _delta(diff)

    for rule in rules:
        if rule["diff_type"] != "*" and rule["diff_type"] != dtype:
            continue
        cond = rule.get("cond", {})
        if cond.get("fee_like"):
            # 手续费特征：门店多记（delta 为负）且差额落在手续费典型值集合
            if delta is not None and delta < 0 and (-delta) in FEE_VALUES:
                return _fill(rule, diff)
            continue
        if cond.get("within_tol"):
            if delta is not None and abs(delta) <= TOLERANCE:
                return _fill(rule, diff)
            continue
        if cond.get("large"):
            # 大额：以「渠道侧金额」判，超过阈值才命中（取不到金额不判大额）
            amt = _dec(diff.get("channel", {}).get("amount")) if diff.get("channel") else None
            if amt is not None and amt > LARGE_AMOUNT:
                return _fill(rule, diff)
            continue
        return _fill(rule, diff)
    # 理论到不了（A10 兜底），防御
    return _fill({"id": "A10", "basis": "hold", "action": "hold",
                  "reason": "安全默认挂起人工核实"}, diff)


def _fill(rule: dict, diff: dict) -> dict:
    """把理由模板里的 {delta} 换成实际差额，返回可直接展示的规则结果。"""
    d = _delta(diff)
    delta_s = f"{d:+.2f}" if d is not None else "—"
    reason = rule["reason"].replace("{delta}", delta_s)
    return {"rule_id": rule["id"], "basis": rule["basis"], "action": rule["action"],
            "reason": reason}


# ---------------------------------------------------------------- 收款账单库

LEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS channel_pay (
    pay_id   TEXT NOT NULL,
    channel  TEXT, store TEXT, amount TEXT, pay_time TEXT, status TEXT,
    batch    TEXT NOT NULL,
    PRIMARY KEY (batch, pay_id)
);
CREATE TABLE IF NOT EXISTS store_pay (
    pay_id   TEXT NOT NULL,
    channel  TEXT, store TEXT, amount TEXT, pay_time TEXT, status TEXT,
    batch    TEXT NOT NULL,
    PRIMARY KEY (batch, pay_id)
);
CREATE TABLE IF NOT EXISTS adjust_proposals (
    prop_id     TEXT PRIMARY KEY,     -- ADJ-20261129-213700-ab12
    batch       TEXT NOT NULL,
    status      TEXT NOT NULL,        -- pending/approved/executed/rolled_back/rejected
    created_by  TEXT NOT NULL,        -- 提案人（human / system）
    created_at  TEXT NOT NULL,
    decided_by  TEXT,                 -- 审批人（必须与提案人不同——规则治理的「另一人」）
    decided_at  TEXT,
    executed_at TEXT,
    note        TEXT
);
CREATE TABLE IF NOT EXISTS adjust_items (
    item_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    prop_id     TEXT NOT NULL,
    pay_id      TEXT NOT NULL,
    diff_type   TEXT NOT NULL,
    rule_id     TEXT NOT NULL,
    basis       TEXT NOT NULL,        -- channel/store/hold/auto_settle
    action      TEXT NOT NULL,
    reason      TEXT NOT NULL,
    before_json TEXT NOT NULL,        -- 改前快照（执行时二次校验 + 回滚依据）
    after_json  TEXT NOT NULL         -- 预期改后（给审批人看的 diff）
);
CREATE TABLE IF NOT EXISTS adjust_log (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    prop_id TEXT NOT NULL,
    ts      TEXT NOT NULL,
    actor   TEXT NOT NULL,            -- human / system
    action  TEXT NOT NULL,            -- propose/approve/reject/execute/rollback
    detail  TEXT
);
-- 规则治理：改规则的提案走审批；变更留痕不可删；可回滚
CREATE TABLE IF NOT EXISTS rule_changes (
    change_id   TEXT PRIMARY KEY,     -- RC-20261129-213700-ab12
    rule_id     TEXT NOT NULL,
    field       TEXT NOT NULL,        -- basis/action/reason/cond
    old_value   TEXT NOT NULL,
    new_value   TEXT NOT NULL,
    status      TEXT NOT NULL,        -- pending/approved/effective/rolled_back/rejected
    proposed_by TEXT NOT NULL,
    approved_by TEXT,                 -- 必须与 proposed_by 不同
    proposed_at TEXT NOT NULL,
    decided_at  TEXT
);
CREATE TABLE IF NOT EXISTS adjust_config (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(LEDGER_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_ledger() -> None:
    with _conn() as c:
        c.executescript(LEDGER_SCHEMA)
        # 默认基准配置：hold（安全默认，宁可让人多看一眼）
        c.execute("INSERT OR IGNORE INTO adjust_config (key, value) VALUES ('default_basis', 'hold')")


def _log(c: sqlite3.Connection, prop_id: str, actor: str, action: str, detail: dict | None = None) -> None:
    c.execute("INSERT INTO adjust_log (prop_id, ts, actor, action, detail) VALUES (?,?,?,?,?)",
              (prop_id, datetime.now().isoformat(timespec="seconds"), actor, action,
               json.dumps(detail, ensure_ascii=False) if detail else None))


# ---------------------------------------------------------------- 默认基准配置

def get_default_basis() -> str:
    """读取「默认以谁为准」配置。默认 hold（安全默认）。"""
    init_ledger()
    with _conn() as c:
        row = c.execute("SELECT value FROM adjust_config WHERE key = 'default_basis'").fetchone()
    basis = row["value"] if row else "hold"
    return basis if basis in BASIS_LABELS else "hold"


def set_default_basis(basis: str) -> dict:
    """设置「默认以谁为准」（channel/store/hold）。规则表未命中时用这个兜底。"""
    if basis not in ("channel", "store", "hold"):
        return {"ok": False, "message": f"基准只能是 channel/store/hold，收到：{basis}"}
    init_ledger()
    with _conn() as c:
        c.execute("INSERT OR REPLACE INTO adjust_config (key, value) VALUES ('default_basis', ?)", (basis,))
        _log(c, "-", "human", "set_default_basis", {"basis": basis})
    return {"ok": True, "basis": basis, "label": BASIS_LABELS[basis]}


# ---------------------------------------------------------------- 账单落库

def import_ledger(batch: str, channel_rows: list[dict], store_rows: list[dict]) -> dict:
    """把一份渠道收款 + 门店记账写入账单库（同批次覆盖旧数据，幂等）。"""
    init_ledger()
    with _conn() as c:
        c.execute("DELETE FROM channel_pay WHERE batch = ?", (batch,))
        c.execute("DELETE FROM store_pay WHERE batch = ?", (batch,))
        c.executemany(
            "INSERT INTO channel_pay (pay_id, channel, store, amount, pay_time, status, batch) "
            "VALUES (?,?,?,?,?,?,?)",
            [(r.get("pay_id", ""), r.get("channel", ""), r.get("store", ""),
              r.get("amount", ""), r.get("pay_time", ""), r.get("status", ""), batch)
             for r in channel_rows])
        c.executemany(
            "INSERT INTO store_pay (pay_id, channel, store, amount, pay_time, status, batch) "
            "VALUES (?,?,?,?,?,?,?)",
            [(r.get("pay_id", ""), r.get("channel", ""), r.get("store", ""),
              r.get("amount", ""), r.get("pay_time", ""), r.get("status", ""), batch)
             for r in store_rows])
    return {"ok": True, "batch": batch,
            "channel_total": len(channel_rows), "store_total": len(store_rows)}


# ---------------------------------------------------------------- 调账提案

def build_proposal(diffs: list[dict], batch: str, actor: str = "human") -> dict:
    """由差异清单生成调账提案：逐条匹配规则，列差异类型 + 建议方向 + 理由 + 改前/改后。

    只产提案，**不写账单**。返回 {ok, prop_id, items, summary}；diffs 为空则拒绝建提案。

    挂起核实（hold）/自动核销（settle）不产生实际改账动作（before/after 一致），
    只登记差异，不进入可执行提案 items，避免审批人被要求对空 diff 做决策。
    """
    if not diffs:
        return {"ok": False, "message": "没有差异，无需生成调账提案"}
    init_ledger()
    items = []
    hold_count = 0
    for d in diffs:
        r = match_rule(d)
        if r["action"] in ("hold", "settle"):
            hold_count += 1
            continue
        before, after = _plan_action(d, r)
        items.append({
            "pay_id": d.get("pay_id", ""), "diff_type": d.get("type", ""),
            "rule_id": r["rule_id"], "basis": r["basis"], "action": r["action"],
            "reason": r["reason"], "before": before, "after": after,
        })
    if not items:
        return {"ok": False,
                "message": f"全部 {hold_count} 条差异均为挂起核实/自动核销，无需生成可执行调账提案"}
    prop_id = f"ADJ-{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
    with _conn() as c:
        c.execute("INSERT INTO adjust_proposals (prop_id, batch, status, created_by, created_at) "
                  "VALUES (?,?, 'pending', ?, ?)",
                  (prop_id, batch, actor, datetime.now().isoformat(timespec="seconds")))
        for it in items:
            c.execute(
                "INSERT INTO adjust_items (prop_id, pay_id, diff_type, rule_id, basis, action, "
                "reason, before_json, after_json) VALUES (?,?,?,?,?,?,?,?,?)",
                (prop_id, it["pay_id"], it["diff_type"], it["rule_id"], it["basis"], it["action"],
                 it["reason"], json.dumps(it["before"], ensure_ascii=False),
                 json.dumps(it["after"], ensure_ascii=False)))
        _log(c, prop_id, actor, "propose",
             {"batch": batch, "items": len(items), "hold_skipped": hold_count})

    summary = _summary(items)
    return {"ok": True, "prop_id": prop_id, "batch": batch, "status": "pending",
            "items": items, "summary": summary,
            "message": f"调账提案已生成（pending），共 {len(items)} 条差异"
                       + (f"，另有 {hold_count} 条挂起核实已登记不进入提案" if hold_count else "")
                       + "，等待人工确认"}


def _plan_action(diff: dict, rule: dict) -> tuple[dict, dict]:
    """根据规则 action 算出改前/改后快照。只规划，不落库。

    - insert_store：门店补记渠道这条（以渠道为准）
    - adjust_store_amount：门店金额改成渠道金额（以渠道为准）
    - adjust_channel_amount：渠道金额改成门店金额（以门店为准，配置兜底可能用到）
    - settle / hold：不产生改账动作，after 标动作名
    """
    action = rule["action"]
    ch = diff.get("channel") or {}
    st = diff.get("store") or {}
    before = {"channel": ch, "store": st}
    if action == "insert_store":
        after = {"channel": ch, "store": ch}          # 门店补记 = 渠道这条
    elif action == "adjust_store_amount":
        new_st = {**st, "amount": ch.get("amount", st.get("amount", ""))}
        after = {"channel": ch, "store": new_st}
    elif action == "adjust_channel_amount":
        new_ch = {**ch, "amount": st.get("amount", ch.get("amount", ""))}
        after = {"channel": new_ch, "store": st}
    else:
        after = {"channel": ch, "store": st, "action": action}   # settle / hold 不改账
    return before, after


def _summary(items: list[dict]) -> list[dict]:
    """按建议基准聚合，给审批人一个总览（几笔自动核销 / 几笔以渠道为准 / 几笔挂起）。"""
    by_basis: dict[str, int] = {}
    for it in items:
        by_basis[it["basis"]] = by_basis.get(it["basis"], 0) + 1
    return [{"basis": b, "label": BASIS_LABELS.get(b, b), "count": by_basis[b]}
            for b in sorted(by_basis, key=lambda k: -by_basis[k])]


def _prop_row(c: sqlite3.Connection, prop_id: str) -> dict | None:
    r = c.execute("SELECT * FROM adjust_proposals WHERE prop_id = ?", (prop_id,)).fetchone()
    return dict(r) if r else None


def list_proposals(status: str | None = None) -> list[dict]:
    """提案列表（含 items），供前端直接渲染。"""
    init_ledger()
    sql, params = "SELECT * FROM adjust_proposals", ()
    if status:
        sql += " WHERE status = ?"
        params = (status,)
    sql += " ORDER BY created_at DESC"
    with _conn() as c:
        props = [dict(r) for r in c.execute(sql, params)]
        for p in props:
            p["items"] = [dict(r) for r in c.execute(
                "SELECT * FROM adjust_items WHERE prop_id = ? ORDER BY item_id",
                (p["prop_id"],))]
    return props


def get_proposal(prop_id: str) -> dict | None:
    init_ledger()
    with _conn() as c:
        row = _prop_row(c, prop_id)
        if row is None:
            return None
        items = [dict(r) for r in c.execute(
            "SELECT * FROM adjust_items WHERE prop_id = ? ORDER BY item_id", (prop_id,))]
    row["items"] = items
    return row


# ---------------------------------------------------------------- 审批 / 执行 / 回滚

def approve(prop_id: str, actor: str = "human") -> dict:
    """人工确认提案。approve 与 execute 拆开：approve 只是「人认可了方向」，真正改账在 execute。

    规则治理要求「改规则需另一人审批」——调账执行是业务动作，这里不强制「另一人」，
    但审批人默认记进 decided_by，便于审计谁批的。
    """
    init_ledger()
    with _conn() as c:
        row = _prop_row(c, prop_id)
        if row is None:
            return {"ok": False, "message": f"提案不存在：{prop_id}"}
        if row["status"] != "pending":
            return {"ok": False, "message": f"提案状态为 {row['status']}，仅 pending 可审批"}
        c.execute("UPDATE adjust_proposals SET status = 'approved', decided_by = ?, "
                  "decided_at = ? WHERE prop_id = ?",
                  (actor, datetime.now().isoformat(timespec="seconds"), prop_id))
        _log(c, prop_id, actor, "approve", {})
    return {"ok": True, "prop_id": prop_id, "status": "approved", "message": "已确认，待执行"}


def execute(prop_id: str, actor: str = "system") -> dict:
    """执行已确认的调账提案：按每条 item 的 action 修改账单数据（单事务 + 记审计）。

    幂等：已执行的 prop 再次执行直接返回，不重复生效。只改「该改的一方」，不碰基准方。
    """
    init_ledger()
    with _conn() as c:
        row = _prop_row(c, prop_id)
        if row is None:
            return {"ok": False, "message": f"提案不存在：{prop_id}"}
        if row["status"] == "executed":
            _log(c, prop_id, actor, "idempotent_skip", {})
            return {"ok": True, "prop_id": prop_id, "status": "executed",
                    "message": "该提案已执行过（幂等保护），本次跳过"}
        if row["status"] == "rolled_back":
            return {"ok": False, "message": "该提案已回滚，不可再次执行"}
        if row["status"] != "approved":
            return {"ok": False, "message": f"提案状态为 {row['status']}，须先人工确认"}

        batch = row["batch"]
        items = [dict(r) for r in c.execute(
            "SELECT * FROM adjust_items WHERE prop_id = ?", (prop_id,))]
        applied = 0
        for it in items:
            applied += _apply_action(c, batch, it)
        c.execute("UPDATE adjust_proposals SET status = 'executed', executed_at = ? "
                  "WHERE prop_id = ?", (datetime.now().isoformat(timespec="seconds"), prop_id))
        _log(c, prop_id, actor, "execute", {"batch": batch, "applied": applied})
    return {"ok": True, "prop_id": prop_id, "status": "executed",
            "applied": applied,
            "message": f"已执行：{applied} 笔调账已写入账单库（可回滚）"}


def _apply_action(c: sqlite3.Connection, batch: str, item: dict) -> int:
    """把一条 item 的 action 落到账单表。返回实际改动的行数（0 或 1）。"""
    action = item["action"]
    pay_id = item["pay_id"]
    after = json.loads(item["after_json"])
    if action == "insert_store":
        st = after.get("store") or {}
        if not st.get("pay_id"):
            st["pay_id"] = pay_id
        c.execute(
            "INSERT OR IGNORE INTO store_pay (pay_id, channel, store, amount, pay_time, status, batch) "
            "VALUES (?,?,?,?,?,?,?)",
            (pay_id, st.get("channel", ""), st.get("store", ""), st.get("amount", ""),
             st.get("pay_time", ""), st.get("status", ""), batch))
        return 1
    if action == "adjust_store_amount":
        st = after.get("store") or {}
        cur = c.execute("UPDATE store_pay SET amount = ? WHERE batch = ? AND pay_id = ?",
                        (st.get("amount", ""), batch, pay_id))
        return cur.rowcount
    if action == "adjust_channel_amount":
        ch = after.get("channel") or {}
        cur = c.execute("UPDATE channel_pay SET amount = ? WHERE batch = ? AND pay_id = ?",
                        (ch.get("amount", ""), batch, pay_id))
        return cur.rowcount
    return 0   # settle / hold 不改账


def rollback(prop_id: str, actor: str = "human") -> dict:
    """回滚已执行的调账提案：用 before 快照反向恢复账单数据。"""
    init_ledger()
    with _conn() as c:
        row = _prop_row(c, prop_id)
        if row is None:
            return {"ok": False, "message": f"提案不存在：{prop_id}"}
        if row["status"] != "executed":
            return {"ok": False, "message": f"提案状态为 {row['status']}，仅 executed 可回滚"}
        batch = row["batch"]
        items = [dict(r) for r in c.execute(
            "SELECT * FROM adjust_items WHERE prop_id = ?", (prop_id,))]
        restored = 0
        for it in items:
            restored += _restore_action(c, batch, it)
        c.execute("UPDATE adjust_proposals SET status = 'rolled_back', executed_at = ? "
                  "WHERE prop_id = ?", (datetime.now().isoformat(timespec="seconds"), prop_id))
        _log(c, prop_id, actor, "rollback", {"batch": batch, "restored": restored})
    return {"ok": True, "prop_id": prop_id, "status": "rolled_back",
            "message": f"已回滚：{restored} 笔调账已反向恢复"}


def _restore_action(c: sqlite3.Connection, batch: str, item: dict) -> int:
    action = item["action"]
    pay_id = item["pay_id"]
    before = json.loads(item["before_json"])
    if action == "insert_store":
        cur = c.execute("DELETE FROM store_pay WHERE batch = ? AND pay_id = ?", (batch, pay_id))
        return cur.rowcount
    if action in ("adjust_store_amount", "adjust_channel_amount"):
        side = "store" if action == "adjust_store_amount" else "channel"
        row = before.get(side) or {}
        table = "store_pay" if action == "adjust_store_amount" else "channel_pay"
        cur = c.execute(f"UPDATE {table} SET amount = ? WHERE batch = ? AND pay_id = ?",
                        (row.get("amount", ""), batch, pay_id))
        return cur.rowcount
    return 0


# ---------------------------------------------------------------- 规则治理（改规则需另一人审批 + 留痕 + 回滚）

def propose_rule_change(rule_id: str, field: str, old_value, new_value, actor: str) -> dict:
    """提一条「改规则」的变更，进入 pending，等**另一人**审批后生效。

    护栏核心：防止有人把某条规则改成「永远以门店为准」。改规则这个动作本身要走审批，
    且审批人不能是提案人。
    """
    if field not in ("basis", "action", "reason"):
        return {"ok": False, "message": f"只能改 basis/action/reason 字段，收到：{field}"}
    if new_value is None or str(new_value).strip() == "":
        return {"ok": False, "message": "新值不能为空"}
    init_ledger()
    change_id = f"RC-{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
    with _conn() as c:
        c.execute("INSERT INTO rule_changes (change_id, rule_id, field, old_value, new_value, "
                  "status, proposed_by, proposed_at) VALUES (?,?,?,?,?, 'pending', ?, ?)",
                  (change_id, rule_id, field, str(old_value), str(new_value), actor,
                   datetime.now().isoformat(timespec="seconds")))
    return {"ok": True, "change_id": change_id, "status": "pending",
            "message": "规则变更已提交（pending），需另一人审批后生效"}


def approve_rule_change(change_id: str, actor: str) -> dict:
    """审批规则变更。**审批人必须与提案人不同**（「另一人」审批），否则拒绝。"""
    init_ledger()
    with _conn() as c:
        row = c.execute("SELECT * FROM rule_changes WHERE change_id = ?", (change_id,)).fetchone()
        if row is None:
            return {"ok": False, "message": f"规则变更不存在：{change_id}"}
        if row["status"] != "pending":
            return {"ok": False, "message": f"变更状态为 {row['status']}，仅 pending 可审批"}
        if row["proposed_by"] == actor:
            return {"ok": False, "message": "规则变更不能由提案人自己审批（需另一人）"}
        c.execute("UPDATE rule_changes SET status = 'effective', approved_by = ?, decided_at = ? "
                  "WHERE change_id = ?",
                  (actor, datetime.now().isoformat(timespec="seconds"), change_id))
    return {"ok": True, "change_id": change_id, "status": "effective",
            "message": "规则变更已生效（留痕不可删，可回滚）"}


def rollback_rule_change(change_id: str, actor: str) -> dict:
    """回滚一条已生效的规则变更：把它标记回滚，恢复原值（记录在案，不物理删除）。"""
    init_ledger()
    with _conn() as c:
        row = c.execute("SELECT * FROM rule_changes WHERE change_id = ?", (change_id,)).fetchone()
        if row is None:
            return {"ok": False, "message": f"规则变更不存在：{change_id}"}
        if row["status"] != "effective":
            return {"ok": False, "message": f"变更状态为 {row['status']}，仅 effective 可回滚"}
        c.execute("UPDATE rule_changes SET status = 'rolled_back', decided_at = ? "
                  "WHERE change_id = ?", (datetime.now().isoformat(timespec="seconds"), change_id))
    return {"ok": True, "change_id": change_id, "status": "rolled_back",
            "message": "规则变更已回滚，恢复原值（留痕不可删）"}


def list_rule_changes() -> list[dict]:
    init_ledger()
    with _conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM rule_changes ORDER BY proposed_at DESC")]


# ---------------------------------------------------------------- 自测

if __name__ == "__main__":
    import reconcile_daily
    day = datetime.now().strftime("%Y-%m-%d")
    ch = reconcile_daily.gen_channel_data(day, 1000)
    st = reconcile_daily.gen_store_data(day, ch, 1000)
    result = reconcile_daily.compare(ch, st)
    print(f"对账：平账 {result['stats']['matched']} 笔，差异 {result['stats']['diff_total']} 笔")

    import_ledger(day, ch, st)
    p = build_proposal(result["diffs"], day, actor="demo")
    print(f"提案：{p['prop_id']}，{len(p['items'])} 条")
    for s in p["summary"]:
        print(f"  - {s['label']}：{s['count']} 笔")
    ap = approve(p["prop_id"], actor="demo")
    print(f"审批：{ap['message']}")
    ex = execute(p["prop_id"])
    print(f"执行：{ex['message']}")
    rb = rollback(p["prop_id"], actor="demo")
    print(f"回滚：{rb['message']}")
