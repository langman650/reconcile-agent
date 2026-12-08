"""四方对账引擎：平台 · 总部 · 渠道 · 门店 三层勾稽 + 差异闭环 + 四方确认。

对应需求文档《门店·总部·渠道·平台四方对账需求文档（FR）.md》的 MVP 范围：
  - 订单层对账（FR-05/06/07）：四方订单匹配、单边缺失、金额/状态不一致、退款追回
  - 资金层对账（FR-08/09）：平台应付计算、可分配金额三方拆分与总额校验
  - 货流层对账（FR-12）：库存勾稽（总部→渠道→门店 三段数量差异）
  - 差异管理（FR-15/16/17/18）：差异单生成、差异字典分类、状态机、调整单
  - 对账确认（FR-19/20）：四方确认单、冻结账期、结算付款申请

设计原则（与现有 reconcile_daily 三方对账完全解耦，不影响其功能）：
  - 单一 SQLite 库 four_party.db 存差异单与确认状态，账期/订单数据落 JSON 快照
  - 演示数据生成器按账期种子幂等可复现，并注入可解释的差异样本
  - 所有金额用 Decimal，所有写操作记录审计（操作人/时间/前后值）
"""
import json
import random
import sqlite3
import time
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

BASE = Path(__file__).resolve().parent
DB_PATH = BASE / "four_party.db"
SNAPSHOT_DIR = BASE / "four_party_snapshots"

# 四方角色
PARTIES = ["平台", "总部", "渠道", "门店"]

# 结算模式（FR 业务模型）
SETTLE_MODES = {
    "A": "平台直签总部：平台→总部→渠道/门店",
    "B": "渠道代签平台：平台→渠道→总部/门店",
    "C": "无渠道（三方）：平台→总部→门店",
    "D": "一件代发：平台→总部/渠道，渠道只核分润",
}

# 差异字典（FR 差异类型与责任判定）
DIFF_TYPES = {
    "time":        {"label": "时间性差异", "default_owner": "挂账跟踪"},
    "fulfill":     {"label": "履约缺失",   "default_owner": "门店/渠道"},
    "doc_error":   {"label": "单据错误",   "default_owner": "录入方"},
    "fee_dispute": {"label": "费用争议",   "default_owner": "总部"},
    "loss":        {"label": "货损与串货", "default_owner": "门店"},
    "fund_pending":{"label": "资金未达",   "default_owner": "财务跟进"},
    "refund_recover":{"label": "退款追回", "default_owner": "门店"},
}

# 差异单状态机（FR-17）：待处理 → 处理中 → 已调整 → 已确认 → 关闭；驳回退回处理中
# value 是「从当前状态允许到达的目标状态名」列表。
DIFF_STATUS_FLOW = {
    "pending":    ["processing", "closed"],        # 待处理：可开始处理 / 直接关闭
    "processing": ["adjusted", "pending"],         # 处理中：可标记已调整 / 驳回退回待处理
    "adjusted":   ["confirmed", "pending"],        # 已调整：可确认 / 驳回退回待处理
    "confirmed":  ["closed", "pending"],           # 已确认：可关闭 / 驳回退回待处理
    "closed":     [],                              # 关闭（终态）
}
DIFF_STATUS_LABEL = {
    "pending": "待处理", "processing": "处理中", "adjusted": "已调整",
    "confirmed": "已确认", "closed": "关闭",
}


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _token(n: int = 6) -> str:
    """生成长度 n 的十六进制随机后缀（用于付款申请单号等需要唯一性的场景）。"""
    import secrets as _secrets
    return _secrets.token_hex(n)


def _conn():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_tables() -> None:
    """建库：差异单表 + 确认表 + 审计表。幂等。"""
    with _conn() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS four_diff(
                diff_no TEXT PRIMARY KEY,
                period TEXT NOT NULL,
                layer TEXT NOT NULL,          -- order / fund / stock
                diff_type TEXT NOT NULL,
                biz_no TEXT NOT NULL,          -- 业务单号
                parties TEXT NOT NULL,         -- 涉及方 JSON 数组
                amount TEXT,                   -- 金额差（可空，货流为数量差）
                qty TEXT,
                reason TEXT,
                owner TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                adjust_note TEXT,
                created_at TEXT,
                updated_at TEXT
            )""")
        con.execute("""
            CREATE TABLE IF NOT EXISTS four_confirm(
                period TEXT PRIMARY KEY,
                status TEXT NOT NULL DEFAULT 'open',   -- open / confirmed / frozen
                parties TEXT,                          -- 各方确认状态 JSON
                net_settle TEXT,
                frozen_at TEXT,
                created_at TEXT
            )""")
        con.execute("""
            CREATE TABLE IF NOT EXISTS four_audit(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT, actor TEXT, action TEXT,
                target TEXT, detail TEXT, status TEXT
            )""")
        con.execute("""
            CREATE TABLE IF NOT EXISTS four_adjust(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                diff_no TEXT NOT NULL,
                orig_amount TEXT, adjust_amount TEXT, after_amount TEXT,
                reason TEXT, actor TEXT, ts TEXT
            )""")
        con.execute("""
            CREATE TABLE IF NOT EXISTS four_settlement(
                settle_no TEXT PRIMARY KEY,
                period TEXT NOT NULL,
                net_settle TEXT,
                actor TEXT, created_at TEXT
            )""")


def _audit(actor: str, action: str, target: str = "", detail: str = "", status: str = "ok") -> None:
    with _conn() as con:
        con.execute(
            "INSERT INTO four_audit(ts,actor,action,target,detail,status) VALUES(?,?,?,?,?,?)",
            (_now(), str(actor or ""), str(action or ""), str(target or ""),
             str(detail or ""), str(status or "")))


def list_audit(limit: int = 200) -> list[dict]:
    """导出四方对账审计日志（four_audit），供管理员日志视图合并展示。"""
    limit = max(1, min(int(limit or 200), 1000))
    init_tables()
    with _conn() as con:
        rows = con.execute("SELECT * FROM four_audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["ip"] = ""
        d["source"] = "four"
        out.append(d)
    return out


# ---------------------------------------------------------------- 演示数据生成（幂等）

def gen_demo_data(period: str, n: int = 40) -> dict:
    """按账期种子生成四方订单数据，注入可解释差异。返回四方数据 + 订单映射。

    幂等：同一 period 每次生成结果一致（random 按 period 播种）。
    差异注入计划（保证演示能看到完整闭环）：
      - 履约缺失 2：平台有订单、门店无核销
      - 金额不一致 3：门店实收 != 平台实付
      - 时间性差异 2：门店核销日跨到下一账期
      - 单据错误 2：渠道出库数量录错
      - 费用争议 1：平台推广费无承担规则
      - 资金未达 1：平台已付、银行未到账
      - 货损 1：门店报损未单据化
    """
    rnd = random.Random(f"four-{period}")
    # 账期基准日：period 若为「YYYY-MM-DD」取当天，若为「YYYY-MM」取当月 1 日
    try:
        d = datetime.strptime(period, "%Y-%m-%d")
    except ValueError:
        try:
            d = datetime.strptime(period, "%Y-%m")
        except ValueError:
            d = datetime.now()
    # 账期当月天数（交易日统一落在账期当月内，避免跨月污染时间性差异判定）
    import calendar as _cal
    days_in_month = _cal.monthrange(d.year, d.month)[1]

    orders = []   # 平台订单（主键 biz_no）
    for i in range(1, n + 1):
        biz_no = f"ORD{period.replace('-', '')}{i:04d}"
        amount = Decimal(f"{rnd.uniform(20, 2000):.2f}")
        commission = (amount * Decimal("0.06")).quantize(Decimal("0.01"))   # 平台佣金 6%
        subsidy = Decimal("0")
        fee = Decimal("0")
        refund = Decimal("0")
        orders.append({
            "biz_no": biz_no,
            "store_code": rnd.choice(["001", "002", "003", "004", "005"]),
            "channel_code": rnd.choice(["CH-A", "CH-B"]),
            "sku": rnd.choice(["SKU-1001", "SKU-1002", "SKU-1003"]),
            "qty": rnd.randint(1, 5),
            "user_paid": amount,            # 用户实付
            "commission": commission,        # 平台佣金
            "subsidy": subsidy,              # 平台补贴
            "fee": fee,                      # 券费/其他扣款
            "refund": refund,                # 退款
            "txn_date": (d.replace(day=1) + timedelta(days=rnd.randint(0, days_in_month - 1))).strftime("%Y-%m-%d"),
            "settle_mode": rnd.choice(["A", "A", "B", "C"]),   # 渠道维度配置，简化到订单
        })

    idx = list(range(n))
    rnd.shuffle(idx)
    cursor = 0
    def take(k):
        nonlocal cursor
        sel = idx[cursor:cursor + k]; cursor += k
        return sel

    # 履约缺失：平台有订单、门店无核销（门店侧不生成核销）
    for i in take(2):
        orders[i]["_fulfill_missing"] = True

    # 金额不一致：门店实收改动
    for i in take(3):
        orders[i]["_store_amount_diff"] = Decimal(f"{rnd.uniform(1, 50):.2f}")

    # 时间性差异：门店核销日跨期
    for i in take(2):
        orders[i]["_store_date_diff"] = True

    # 单据错误：渠道出库数量录错
    for i in take(2):
        orders[i]["_channel_qty_diff"] = rnd.choice([-1, 1])

    # 费用争议：平台推广费无承担规则
    for i in take(1):
        orders[i]["fee"] = Decimal(f"{rnd.uniform(5, 30):.2f}")
        orders[i]["_fee_unassigned"] = True

    # 资金未达：平台已付、银行未到账
    for i in take(1):
        orders[i]["_bank_missing"] = True

    # 货损：门店报损未单据化
    for i in take(1):
        orders[i]["_store_loss"] = True

    # 构建四方视图
    platform = []  # 平台订单（含结算明细）
    hq = []        # 总部台账（订单汇总 + 应收）
    channel = []   # 渠道出库（供货）
    store = []     # 门店核销
    mapping = {}   # biz_no -> 四方单据号

    for o in orders:
        biz = o["biz_no"]
        mapping[biz] = {
            "platform_order": biz,
            "hq_order": f"HQ{biz[3:]}",
            "channel_delivery": f"DL{biz[3:]}",
            "store_verify": f"VF{biz[3:]}",
        }
        # 平台侧（始终存在）
        platform.append({
            "biz_no": biz, "user_paid": o["user_paid"], "commission": o["commission"],
            "subsidy": o["subsidy"], "fee": o["fee"], "refund": o["refund"],
            "txn_date": o["txn_date"], "settle_mode": o["settle_mode"],
            "store_code": o["store_code"], "channel_code": o["channel_code"],
            "sku": o["sku"], "qty": o["qty"],
            "_fee_unassigned": o.get("_fee_unassigned", False),
            "_bank_missing": o.get("_bank_missing", False),
        })
        # 总部侧（订单汇总，应收 = 平台应付拆分前）
        hq.append({
            "biz_no": biz, "hq_order": mapping[biz]["hq_order"],
            "amount": o["user_paid"], "txn_date": o["txn_date"],
            "store_code": o["store_code"], "channel_code": o["channel_code"],
            "sku": o["sku"], "qty": o["qty"],
        })
        # 渠道侧（出库/供货）
        ch_qty = o["qty"]
        if o.get("_channel_qty_diff"):
            ch_qty = o["qty"] + o["_channel_qty_diff"]
        channel.append({
            "biz_no": biz, "delivery_no": mapping[biz]["channel_delivery"],
            "qty": ch_qty, "txn_date": o["txn_date"],
            "channel_code": o["channel_code"], "sku": o["sku"],
        })
        # 门店侧（核销）：履约缺失的单不生成；时间性差异改日期；金额差异改实收；货损减数量
        if o.get("_fulfill_missing"):
            continue
        verify_date = o["txn_date"]
        if o.get("_store_date_diff"):
            nxt = (datetime.strptime(verify_date, "%Y-%m-%d") + timedelta(days=35)).strftime("%Y-%m-%d")
            verify_date = nxt
        store_amount = o["user_paid"]
        if o.get("_store_amount_diff"):
            store_amount = o["user_paid"] + o["_store_amount_diff"]
        store_qty = o["qty"]
        if o.get("_store_loss"):
            store_qty = o["qty"] - 1
        store.append({
            "biz_no": biz, "verify_no": mapping[biz]["store_verify"],
            "amount": store_amount, "qty": store_qty,
            "verify_date": verify_date,
            "store_code": o["store_code"], "sku": o["sku"],
        })

    return {
        "period": period,
        "orders": orders,
        "platform": platform,
        "hq": hq,
        "channel": channel,
        "store": store,
        "mapping": mapping,
    }


# ---------------------------------------------------------------- 三层勾稽

def _d(s) -> Decimal:
    try:
        return Decimal(str(s))
    except (InvalidOperation, ValueError):
        return Decimal("0")


def run_reconcile(data: dict) -> dict:
    """对四方数据执行三层勾稽，返回对账结果（匹配/差异/统计/资金拆分/货流勾稽）。"""
    period = data["period"]
    platform = {p["biz_no"]: p for p in data["platform"]}
    hq = {h["biz_no"]: h for h in data["hq"]}
    channel = {c["biz_no"]: c for c in data["channel"]}
    store = {s["biz_no"]: s for s in data["store"]}
    all_biz = sorted(set(platform) | set(hq) | set(channel) | set(store))

    diffs = []
    matched = 0
    fund_rows = []    # 资金层拆分结果（逐单）
    stock_rows = []   # 货流层勾稽结果（按 SKU/门店）

    # ---- 订单层（FR-05/07）：四方订单匹配 + 履约状态 ----
    for biz in all_biz:
        p, h, c, s = platform.get(biz), hq.get(biz), channel.get(biz), store.get(biz)
        present = [k for k, v in (("平台", p), ("总部", h), ("渠道", c), ("门店", s)) if v]
        if len(present) == 4:
            matched += 1
        else:
            missing = [k for k in ("平台", "总部", "渠道", "门店")
                       if not {"平台": p, "总部": h, "渠道": c, "门店": s}[k]]
            diffs.append({
                "layer": "order", "diff_type": "fulfill", "biz_no": biz,
                "parties": present, "amount": None, "qty": None,
                "reason": f"单边缺失，缺：{'、'.join(missing)}",
                "owner": DIFF_TYPES["fulfill"]["default_owner"],
            })

        # 金额不一致（门店实收 vs 平台实付，仅双方都存在时）
        if p and s and _d(p["user_paid"]) != _d(s["amount"]):
            delta = _d(p["user_paid"]) - _d(s["amount"])
            diffs.append({
                "layer": "order", "diff_type": "doc_error", "biz_no": biz,
                "parties": ["平台", "门店"], "amount": str(delta), "qty": None,
                "reason": f"门店实收({s['amount']})与平台实付({p['user_paid']})不一致",
                "owner": DIFF_TYPES["doc_error"]["default_owner"],
            })

        # 履约缺失：平台已结算但门店无核销（已在单边缺失覆盖）；门店核销但渠道无出库
        if s and not c:
            diffs.append({
                "layer": "order", "diff_type": "fulfill", "biz_no": biz,
                "parties": ["门店"], "amount": None, "qty": None,
                "reason": "门店已核销但渠道无出库记录",
                "owner": DIFF_TYPES["fulfill"]["default_owner"],
            })

        # 时间性差异：门店核销日与平台交易日不在同一自然月（归期不同）
        if p and s:
            pt = (p.get("txn_date") or "")[:7]
            st = (s.get("verify_date") or "")[:7]
            if pt and st and pt != st:
                diffs.append({
                    "layer": "order", "diff_type": "time", "biz_no": biz,
                    "parties": ["平台", "门店"], "amount": None, "qty": None,
                    "reason": f"平台交易日({p['txn_date']})与门店核销日({s['verify_date']})跨账期",
                    "owner": DIFF_TYPES["time"]["default_owner"],
                })

        # 退款追回（FR-06）：平台有退款
        # 已核销订单的退款 → 生成追回差异单（无法静默忽略）；未核销退款 → 冲回当期（不生成差异）
        if p and _d(p["refund"]) > 0:
            if s:
                diffs.append({
                    "layer": "order", "diff_type": "refund_recover", "biz_no": biz,
                    "parties": ["平台", "门店"], "amount": str(p["refund"]), "qty": None,
                    "reason": f"平台退款 {p['refund']} 但门店已核销，需追回款项",
                    "owner": DIFF_TYPES["refund_recover"]["default_owner"],
                })

    # ---- 资金层（FR-08/09）：平台应付 + 可分配金额拆分 ----
    total_payable = Decimal("0")
    total_split = Decimal("0")
    for biz, p in platform.items():
        # 平台应付 = 用户实付 - 平台佣金 - 退款 + 平台补贴 - 其他扣款
        payable = _d(p["user_paid"]) - _d(p["commission"]) - _d(p["refund"]) \
                  + _d(p["subsidy"]) - _d(p["fee"])
        total_payable += payable
        # 可分配金额拆分为总部留存/渠道分润/门店履约款（简化规则：总部60%渠道15%门店25%）
        hq_keep = (payable * Decimal("0.60")).quantize(Decimal("0.01"))
        ch_share = (payable * Decimal("0.15")).quantize(Decimal("0.01"))
        st_fee = (payable - hq_keep - ch_share).quantize(Decimal("0.01"))
        total_split += hq_keep + ch_share + st_fee
        fund_rows.append({
            "biz_no": biz, "payable": str(payable),
            "hq_keep": str(hq_keep), "channel_share": str(ch_share), "store_fee": str(st_fee),
            "split_sum": str(hq_keep + ch_share + st_fee),
            "split_ok": (hq_keep + ch_share + st_fee) == payable,
        })
        # 拆分总额校验（FR-09）
        if (hq_keep + ch_share + st_fee) != payable:
            diffs.append({
                "layer": "fund", "diff_type": "fee_dispute", "biz_no": biz,
                "parties": ["总部", "渠道", "门店"], "amount": str((hq_keep + ch_share + st_fee) - payable),
                "qty": None, "reason": "三方拆分之和与平台应付不等",
                "owner": DIFF_TYPES["fee_dispute"]["default_owner"],
            })
        # 费用争议：无承担规则的费用
        if p.get("_fee_unassigned") and _d(p["fee"]) > 0:
            diffs.append({
                "layer": "fund", "diff_type": "fee_dispute", "biz_no": biz,
                "parties": ["平台"], "amount": str(p["fee"]), "qty": None,
                "reason": f"平台推广费 {p['fee']} 无承担规则，进入待定池",
                "owner": DIFF_TYPES["fee_dispute"]["default_owner"],
            })
        # 资金未达：平台已付、银行未到账
        if p.get("_bank_missing"):
            diffs.append({
                "layer": "fund", "diff_type": "fund_pending", "biz_no": biz,
                "parties": ["平台", "总部"], "amount": str(payable), "qty": None,
                "reason": "平台已结算但银行未到账",
                "owner": DIFF_TYPES["fund_pending"]["default_owner"],
            })

    # ---- 货流层（FR-12）：库存勾稽 ----
    # 按 SKU 汇总各段数量：渠道出库 vs 门店核销 vs 总部订单量
    qty_by_sku = {}
    for biz, c in channel.items():
        qty_by_sku.setdefault(c.get("sku", "?"), {}).setdefault("channel", 0)
        qty_by_sku[c["sku"]]["channel"] += c.get("qty", 0)
    for biz, s in store.items():
        qty_by_sku.setdefault(s.get("sku", "?"), {}).setdefault("store", 0)
        qty_by_sku[s["sku"]]["store"] += s.get("qty", 0)
    for biz, p in platform.items():
        qty_by_sku.setdefault(p.get("sku", "?"), {}).setdefault("hq", 0)
        qty_by_sku[p["sku"]]["hq"] += p.get("qty", 0)

    for sku, q in sorted(qty_by_sku.items()):
        hq_q = q.get("hq", 0)
        ch_q = q.get("channel", 0)
        st_q = q.get("store", 0)
        row = {"sku": sku, "hq_qty": hq_q, "channel_qty": ch_q, "store_qty": st_q,
               "hq_channel_gap": ch_q - hq_q, "channel_store_gap": st_q - ch_q}
        stock_rows.append(row)
        if row["hq_channel_gap"] != 0:
            diffs.append({
                "layer": "stock", "diff_type": "loss", "biz_no": f"SKU:{sku}",
                "parties": ["总部", "渠道"], "amount": None,
                "qty": str(row["hq_channel_gap"]),
                "reason": f"总部→渠道数量差异（渠道 {ch_q} vs 总部 {hq_q}）",
                "owner": DIFF_TYPES["loss"]["default_owner"],
            })
        if row["channel_store_gap"] != 0:
            diffs.append({
                "layer": "stock", "diff_type": "loss", "biz_no": f"SKU:{sku}",
                "parties": ["渠道", "门店"], "amount": None,
                "qty": str(row["channel_store_gap"]),
                "reason": f"渠道→门店数量差异（门店 {st_q} vs 渠道 {ch_q}）",
                "owner": DIFF_TYPES["loss"]["default_owner"],
            })

    stats = {
        "order_total": len(all_biz),
        "matched": matched,
        "diff_total": len(diffs),
        "payable_total": str(total_payable),
        "split_total": str(total_split),
        "fund_balanced": (total_payable == total_split),
    }
    return {
        "period": period, "stats": stats, "diffs": diffs,
        "fund_rows": fund_rows, "stock_rows": stock_rows,
    }


# ---------------------------------------------------------------- 差异单持久化

def _diff_no(period: str, d: dict) -> str:
    """确定性差异单号：由账期 + 层 + 类型 + 业务单号决定，保证同差异重跑幂等（不新增）。
    清单验收口径：同单 + 同层 + 同类型重跑不新增。"""
    import hashlib
    key = f"{period}|{d.get('layer','')}|{d.get('diff_type','')}|{d.get('biz_no','')}|{d.get('reason','')}"
    h = hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]
    return f"DF-{period.replace('-', '')}-{d.get('layer','?')}-{h}"


def persist_result(period: str, result: dict, data: dict | None = None,
                   actor: str = "system") -> dict:
    """把对账结果落库：差异生成唯一差异单；账期确认状态初始化。幂等（同账期重跑先清旧单再重放）。"""
    init_tables()
    if data is not None:
        _save_snapshot(period, {**result, "platform": data.get("platform", []),
                                "hq": data.get("hq", []), "channel": data.get("channel", []),
                                "store": data.get("store", [])})
    with _conn() as con:
        # 重跑幂等：先清该账期的差异单（不删除已关闭/已确认的？——按 FR 可重复执行，重跑生成新计算版本）
        # 简单起见：仅当该账期尚未确认时允许重跑；已确认则拒绝重跑（FR-20 冻结）
        row = con.execute("SELECT status FROM four_confirm WHERE period=?", (period,)).fetchone()
        if row and row["status"] in ("confirmed", "frozen"):
            raise ValueError(f"账期 {period} 已确认冻结，不可重跑对账")
        con.execute("DELETE FROM four_diff WHERE period=?", (period,))
        con.execute("INSERT OR REPLACE INTO four_confirm(period,status,parties,created_at) VALUES(?,?,?,?)",
                    (period, "open", json.dumps({}), _now()))
        for d in result["diffs"]:
            con.execute(
                """INSERT INTO four_diff(diff_no,period,layer,diff_type,biz_no,parties,amount,qty,reason,owner,status,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (_diff_no(period, d), period, d["layer"], d["diff_type"], d["biz_no"],
                 json.dumps(d["parties"], ensure_ascii=False), d.get("amount"), d.get("qty"),
                 d["reason"], d["owner"], "pending", _now(), _now()))
    _audit(actor, "reconcile_run", period, f"生成差异 {result['stats']['diff_total']} 条")
    return {"period": period, "diff_total": result["stats"]["diff_total"]}


def list_diffs(period: str, status: str = "", layer: str = "") -> list[dict]:
    init_tables()
    q = "SELECT * FROM four_diff WHERE period=?"
    args = [period]
    if status:
        q += " AND status=?"; args.append(status)
    if layer:
        q += " AND layer=?"; args.append(layer)
    q += " ORDER BY created_at DESC"
    with _conn() as con:
        rows = con.execute(q, args).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["parties"] = json.loads(d["parties"])
        out.append(d)
    return out


def _load_snapshot(period: str) -> dict | None:
    p = SNAPSHOT_DIR / f"{period}.json"
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def _save_snapshot(period: str, result: dict) -> None:
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    (SNAPSHOT_DIR / f"{period}.json").write_text(
        json.dumps(result, ensure_ascii=False, default=str), encoding="utf-8")


# ---------------------------------------------------------------- 差异单流转（FR-17）

def _next_status(cur: str, action: str) -> str | None:
    """action 名统一映射到目标状态，再校验目标状态是否在当前状态的允许流转列表里。"""
    flow = DIFF_STATUS_FLOW.get(cur, [])
    target = {
        "assign": "processing", "process": "processing", "start": "processing",
        "adjust": "adjusted", "adjusted": "adjusted", "mark_adjusted": "adjusted",
        "confirm": "confirmed", "confirmed": "confirmed",
        "close": "closed", "closed": "closed",
        "reject": "pending", "back": "pending",
    }.get(action)
    if target is None:
        return None
    return target if target in flow else None


def transition(diff_no: str, action: str, actor: str, note: str = "") -> dict:
    """差异单状态流转，写审计。"""
    init_tables()
    with _conn() as con:
        row = con.execute("SELECT * FROM four_diff WHERE diff_no=?", (diff_no,)).fetchone()
        if not row:
            return {"ok": False, "message": f"差异单 {diff_no} 不存在"}
        cur = row["status"]
        target = _next_status(cur, action)
        if target is None:
            return {"ok": False, "message": f"状态 {DIFF_STATUS_LABEL[cur]} 不允许 {action} 操作"}
        con.execute("UPDATE four_diff SET status=?, updated_at=?, adjust_note=? WHERE diff_no=?",
                    (target, _now(), note or row["adjust_note"], diff_no))
    _audit(actor, f"diff_{action}", diff_no,
           f"{DIFF_STATUS_LABEL[cur]} → {DIFF_STATUS_LABEL[target]}" + (f"（{note}）" if note else ""))
    return {"ok": True, "diff_no": diff_no, "from": cur, "to": target,
            "from_label": DIFF_STATUS_LABEL[cur], "to_label": DIFF_STATUS_LABEL[target]}


# ---------------------------------------------------------------- 调整单（FR-18）

def add_adjust(diff_no: str, adjust_amount: str, reason: str, actor: str) -> dict:
    """为差异单登记调整单（保留原值/调整值/调整后值）。已关闭的差异单不可再调整。"""
    init_tables()
    with _conn() as con:
        row = con.execute("SELECT * FROM four_diff WHERE diff_no=?", (diff_no,)).fetchone()
        if not row:
            return {"ok": False, "message": f"差异单 {diff_no} 不存在"}
        if row["status"] == "closed":
            return {"ok": False, "message": f"差异单 {diff_no} 已关闭，不可再登记调整"}
        orig = row["amount"] or "0"
        try:
            after = str(_d(orig) + _d(adjust_amount))
        except Exception:
            return {"ok": False, "message": "调整金额不是合法数字"}
        con.execute(
            "INSERT INTO four_adjust(diff_no,orig_amount,adjust_amount,after_amount,reason,actor,ts) VALUES(?,?,?,?,?,?,?)",
            (diff_no, orig, adjust_amount, after, reason, actor, _now()))
        con.execute("UPDATE four_diff SET amount=?, updated_at=? WHERE diff_no=?",
                    (after, _now(), diff_no))
    _audit(actor, "diff_adjust", diff_no,
           f"调整 {adjust_amount}（{orig} → {after}）原因：{reason}")
    return {"ok": True, "diff_no": diff_no, "orig": orig, "adjust": adjust_amount, "after": after}


def list_adjusts(diff_no: str) -> list[dict]:
    init_tables()
    with _conn() as con:
        rows = con.execute("SELECT * FROM four_adjust WHERE diff_no=? ORDER BY id", (diff_no,)).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- 四方确认（FR-19/20）

def get_confirm(period: str) -> dict:
    init_tables()
    with _conn() as con:
        row = con.execute("SELECT * FROM four_confirm WHERE period=?", (period,)).fetchone()
    if not row:
        return {"period": period, "status": "open", "parties": {}, "net_settle": None}
    d = dict(row)
    d["parties"] = json.loads(d["parties"] or "{}")
    return d


def confirm_party(period: str, party: str, actor: str) -> dict:
    """某一方确认。四方都确认后冻结账期。"""
    if party not in PARTIES:
        return {"ok": False, "message": f"无效角色：{party}"}
    init_tables()
    with _conn() as con:
        row = con.execute("SELECT * FROM four_confirm WHERE period=?", (period,)).fetchone()
        if not row:
            return {"ok": False, "message": f"账期 {period} 尚未对账"}
        if row["status"] in ("confirmed", "frozen"):
            return {"ok": False, "message": f"账期 {period} 已冻结，不可重复确认"}
        parties = json.loads(row["parties"] or "{}")
        parties[party] = {"actor": actor, "ts": _now()}
        all_done = all(p in parties for p in PARTIES)
        new_status = "frozen" if all_done else "open"
        con.execute("UPDATE four_confirm SET status=?, parties=?, frozen_at=? WHERE period=?",
                    (new_status, json.dumps(parties, ensure_ascii=False),
                     _now() if all_done else row["frozen_at"], period))
    _audit(actor, "confirm_party", period, f"{party} 确认")
    return {"ok": True, "period": period, "party": party, "all_confirmed": all_done,
            "status": new_status}


def generate_settlement(period: str, actor: str) -> dict:
    """FR-20：四方确认后生成结算付款申请（唯一单号 + 落库留痕）。未确认账期拒绝。"""
    c = get_confirm(period)
    if c["status"] not in ("confirmed", "frozen"):
        return {"ok": False, "message": f"账期 {period} 尚未四方确认，不可生成付款申请"}
    # 净结算额 = 平台应付 - 已确认差异调整（简化：直接取资金层应付合计）
    result = _load_snapshot(period)
    payable = result["stats"]["payable_total"] if result else "0"
    init_tables()
    with _conn() as con:
        existing = con.execute("SELECT settle_no FROM four_settlement WHERE period=?", (period,)).fetchone()
        if existing:
            return {"ok": True, "period": period, "net_settle": payable,
                    "settle_no": existing["settle_no"],
                    "message": f"账期 {period} 已生成过付款申请：{existing['settle_no']}，净结算额 {payable} 元"}
        settle_no = f"STL-{period.replace('-', '')}-{_token(4)}"
        con.execute("INSERT INTO four_settlement(settle_no,period,net_settle,actor,created_at) VALUES(?,?,?,?,?)",
                    (settle_no, period, payable, actor, _now()))
    _audit(actor, "settlement_request", period, f"生成付款申请 {settle_no}，净结算额 {payable}")
    return {"ok": True, "period": period, "net_settle": payable, "settle_no": settle_no,
            "message": f"结算付款申请已生成（{settle_no}），净结算额 {payable} 元"}


# ---------------------------------------------------------------- 汇总看板（FR-22 简化）

def dashboard(period: str) -> dict:
    """对账看板：订单量、GMV、平台应付、差异金额、差异率、闭环天数（简化）。"""
    result = _load_snapshot(period)
    if not result:
        return {"period": period, "orders": 0, "gmv": "0", "payable": "0",
                "diff_count": 0, "diff_amount": "0", "diff_rate": "0"}
    diffs = list_diffs(period)
    diff_amount = sum(_d(d["amount"]) for d in diffs if d.get("amount"))
    stats = result["stats"]
    orders = stats["order_total"]
    gmv = str(sum(_d(p["user_paid"]) for p in result.get("platform", [])) if result.get("platform") else 0)
    payable = stats["payable_total"]
    return {
        "period": period, "orders": orders, "gmv": gmv, "payable": payable,
        "diff_count": stats["diff_total"], "diff_amount": str(diff_amount),
        "diff_rate": f"{stats['diff_total'] / orders * 100:.1f}%" if orders else "0%",
    }


def list_periods() -> list[dict]:
    """列出已对账的账期。"""
    init_tables()
    with _conn() as con:
        rows = con.execute("SELECT period,status,created_at,frozen_at FROM four_confirm ORDER BY period DESC").fetchall()
    return [dict(r) for r in rows]


def run_demo_and_persist(period: str, n: int = 40, actor: str = "system") -> dict:
    """高层编排：生成演示数据 → 三层勾稽 → 落库 + 快照。返回对账结果概览。"""
    data = gen_demo_data(period, n)
    result = run_reconcile(data)
    persist_result(period, result, data, actor=actor)
    return {"period": period, "stats": result["stats"],
            "diff_total": result["stats"]["diff_total"],
            "fund_rows": result["fund_rows"], "stock_rows": result["stock_rows"]}


# ---------------------------------------------------------------- 四方数据模板 + 导入（真实数据对账）

# 四方数据最小字段集：业务单号(biz_no)是四方对齐主键，其余按角色取各自字段。
# 模板分四个 sheet：平台结算单 / 总部台账 / 渠道出库单 / 门店核销单。
FOUR_SHEETS = ["平台结算单", "总部台账", "渠道出库单", "门店核销单"]

# 每个 sheet 的列：(内部字段名, 中文表头)。biz_no 四方通用。
FOUR_COLUMNS = {
    "平台结算单": [
        ("biz_no", "业务单号"), ("user_paid", "用户实付(元)"), ("commission", "平台佣金(元)"),
        ("subsidy", "平台补贴(元)"), ("fee", "券费/其他扣款(元)"), ("refund", "退款(元)"),
        ("txn_date", "交易日"), ("settle_mode", "结算模式(A/B/C/D)"),
        ("store_code", "门店编码"), ("channel_code", "渠道编码"), ("sku", "SKU"), ("qty", "数量"),
    ],
    "总部台账": [
        ("biz_no", "业务单号"), ("amount", "汇总金额(元)"), ("txn_date", "交易日"),
        ("store_code", "门店编码"), ("channel_code", "渠道编码"), ("sku", "SKU"), ("qty", "数量"),
    ],
    "渠道出库单": [
        ("biz_no", "业务单号"), ("qty", "出库数量"), ("txn_date", "出库日"),
        ("channel_code", "渠道编码"), ("sku", "SKU"),
    ],
    "门店核销单": [
        ("biz_no", "业务单号"), ("amount", "实收(元)"), ("qty", "核销数量"),
        ("verify_date", "核销日"), ("store_code", "门店编码"), ("sku", "SKU"),
    ],
}

# 四方 sheet 示例行（合法数据，供用户照着改）
FOUR_EXAMPLES = {
    "平台结算单": ["ORD202612010001", "199.00", "11.94", "0", "0", "0",
                    "2026-12-01", "A", "001", "CH-A", "SKU-1001", "2"],
    "总部台账":    ["ORD202612010001", "199.00", "2026-12-01", "001", "CH-A", "SKU-1001", "2"],
    "渠道出库单":  ["ORD202612010001", "2", "2026-12-01", "CH-A", "SKU-1001"],
    "门店核销单":  ["ORD202612010001", "199.00", "2", "2026-12-01", "001", "SKU-1001"],
}


class FourTemplateError(Exception):
    """四方数据模板校验错误。"""


def _cell_str(c) -> str:
    if c is None:
        return ""
    s = str(c).strip()
    return s


def build_four_template_xlsx() -> bytes:
    """生成四方数据模板：4 个数据 sheet（各含表头+一行示例）+ 1 个填写说明 sheet。"""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
    except ImportError as exc:
        raise FourTemplateError("服务端未安装 openpyxl，无法生成四方数据模板") from exc
    import io
    wb = Workbook()
    widths = (24, 16, 14, 14, 16, 14, 14, 16, 14, 14, 12, 10)
    for idx, sheet_name in enumerate(FOUR_SHEETS):
        ws = wb.active if idx == 0 else wb.create_sheet()
        ws.title = sheet_name
        cols = FOUR_COLUMNS[sheet_name]
        ws.append([label for _, label in cols])
        ws.append(FOUR_EXAMPLES[sheet_name])
        for cell in ws[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="C0504D")
            cell.alignment = Alignment(horizontal="center")
        for j in range(1, len(cols) + 1):
            ws.column_dimensions[chr(64 + j)].width = widths[min(j - 1, len(widths) - 1)]
        ws.freeze_panes = "A2"
    notes = wb.create_sheet("填写说明")
    lines = (
        "四方对账数据模板：平台结算单 / 总部台账 / 渠道出库单 / 门店核销单 四个 sheet 各填一份数据。",
        "1. 「业务单号」是四方对齐的主键，四方都必须填同一套单号（通常为平台订单号），列标题不可改动、不可增删列。",
        "2. 金额(元) 填数字（如 199.00）；日期格式 YYYY-MM-DD；结算模式限 A/B/C/D；门店/渠道编码、SKU 四方保持一致。",
        "3. 填好后每个 sheet 各另存为一份 xlsx 文件（共 4 份）上传，或只上传其中需要核对的几方。",
        "4. 也支持 CSV：单个 sheet 的列标题与这里一致，UTF-8 编码；一次导入需上传 4 份文件对应四方。",
        "5. 导入后系统按「业务单号」做订单层匹配、按金额做资金层勾稽、按数量做货流层勾稽，差异自动生成差异单。",
    )
    for line in lines:
        notes.append([line])
    notes.column_dimensions["A"].width = 110
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _read_sheet_rows(data: bytes, filename: str, sheet_name: str) -> list[dict]:
    """解析单个上传文件（Excel 或 CSV），按四方列定义归一化为 {内部字段名: 值} 的行列表。"""
    key_by_label = {label: key for key, label in FOUR_COLUMNS[sheet_name]}
    if filename.lower().endswith((".xlsx", ".xlsm", ".xls")):
        import io
        from openpyxl import load_workbook
        try:
            wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            ws = wb.worksheets[0]
            matrix = [[_cell_str(c) for c in row] for row in ws.iter_rows(values_only=True)]
            wb.close()
        except Exception as exc:
            raise FourTemplateError(f"{sheet_name} Excel 解析失败：{exc}") from exc
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise FourTemplateError(f"{sheet_name} 文件编码不是 UTF-8：{exc}")
        matrix = [line.split(",") for line in text.splitlines() if line.strip()]
        matrix = [[_cell_str(c) for c in row] for row in matrix]
    if not matrix:
        raise FourTemplateError(f"{sheet_name} 文件为空")
    # 找表头行（含「业务单号」列）
    header_idx = None
    for i, row in enumerate(matrix[:10]):
        if "业务单号" in row:
            header_idx = i
            break
    if header_idx is None:
        raise FourTemplateError(f"{sheet_name} 找不到表头行（应有「业务单号」列），请下载四方数据模板照着填")
    headers = matrix[header_idx]
    keys = []
    for h in headers:
        if h in key_by_label:
            keys.append(key_by_label[h])
        else:
            keys.append(None)
    rows: list[dict] = []
    for row in matrix[header_idx + 1:]:
        if not any(row):
            continue
        rec = {}
        for j, key in enumerate(keys):
            if key is None or j >= len(row):
                continue
            rec[key] = row[j]
        if rec.get("biz_no"):
            rows.append(rec)
    return rows


def import_and_reconcile(period: str, files: dict[str, tuple[bytes, str]],
                         actor: str = "human") -> dict:
    """解析用户上传的四方数据文件并对账。

    files: {sheet_name: (bytes, filename)}，sheet_name ∈ FOUR_SHEETS。
    返回与 run_demo_and_persist 一致的对账结果概览。actor 为导入操作人（服务端传入）。
    """
    parsed = {}
    for sheet in FOUR_SHEETS:
        if sheet in files and files[sheet]:
            data, fname = files[sheet]
            rows = _read_sheet_rows(data, fname, sheet)
            parsed[sheet] = rows
    # 至少要有平台结算单（资金层起点）；其余缺省视为该方无记录（会生成单边缺失差异）
    if "平台结算单" not in parsed or not parsed["平台结算单"]:
        raise FourTemplateError("缺少「平台结算单」数据，无法对账")
    platform_rows = parsed.get("平台结算单", [])
    hq_rows = parsed.get("总部台账", [])
    channel_rows = parsed.get("渠道出库单", [])
    store_rows = parsed.get("门店核销单", [])

    platform, hq, channel, store = [], [], [], []
    mapping = {}
    for r in platform_rows:
        biz = r["biz_no"]
        mapping[biz] = {
            "platform_order": biz, "hq_order": f"HQ{biz[3:] if biz.startswith('ORD') else biz}",
            "channel_delivery": f"DL{biz[3:] if biz.startswith('ORD') else biz}",
            "store_verify": f"VF{biz[3:] if biz.startswith('ORD') else biz}",
        }
        platform.append({
            "biz_no": biz, "user_paid": r.get("user_paid", "0"), "commission": r.get("commission", "0"),
            "subsidy": r.get("subsidy", "0"), "fee": r.get("fee", "0"), "refund": r.get("refund", "0"),
            "txn_date": r.get("txn_date", ""), "settle_mode": (r.get("settle_mode", "") or "A").upper(),
            "store_code": r.get("store_code", ""), "channel_code": r.get("channel_code", ""),
            "sku": r.get("sku", ""), "qty": int(float(r.get("qty", "0") or 0)),
        })
    for r in hq_rows:
        biz = r["biz_no"]
        if biz not in mapping:
            mapping[biz] = {"platform_order": biz, "hq_order": f"HQ{biz}",
                            "channel_delivery": f"DL{biz}", "store_verify": f"VF{biz}"}
        hq.append({
            "biz_no": biz, "hq_order": mapping[biz]["hq_order"], "amount": r.get("amount", "0"),
            "txn_date": r.get("txn_date", ""), "store_code": r.get("store_code", ""),
            "channel_code": r.get("channel_code", ""), "sku": r.get("sku", ""),
            "qty": int(float(r.get("qty", "0") or 0)),
        })
    for r in channel_rows:
        biz = r["biz_no"]
        if biz not in mapping:
            mapping[biz] = {"platform_order": biz, "hq_order": f"HQ{biz}",
                            "channel_delivery": f"DL{biz}", "store_verify": f"VF{biz}"}
        channel.append({
            "biz_no": biz, "delivery_no": mapping[biz]["channel_delivery"],
            "qty": int(float(r.get("qty", "0") or 0)), "txn_date": r.get("txn_date", ""),
            "channel_code": r.get("channel_code", ""), "sku": r.get("sku", ""),
        })
    for r in store_rows:
        biz = r["biz_no"]
        if biz not in mapping:
            mapping[biz] = {"platform_order": biz, "hq_order": f"HQ{biz}",
                            "channel_delivery": f"DL{biz}", "store_verify": f"VF{biz}"}
        store.append({
            "biz_no": biz, "verify_no": mapping[biz]["store_verify"],
            "amount": r.get("amount", "0"), "qty": int(float(r.get("qty", "0") or 0)),
            "verify_date": r.get("verify_date", ""), "store_code": r.get("store_code", ""),
            "sku": r.get("sku", ""),
        })

    data = {"period": period, "orders": platform, "platform": platform,
            "hq": hq, "channel": channel, "store": store, "mapping": mapping}
    result = run_reconcile(data)
    persist_result(period, result, data, actor=actor)
    _audit(actor, "import_reconcile", period,
           f"导入四方数据并对账：差异 {result['stats']['diff_total']} 条")
    return {"period": period, "stats": result["stats"],
            "diff_total": result["stats"]["diff_total"],
            "fund_rows": result["fund_rows"], "stock_rows": result["stock_rows"],
            "imported": {"平台结算单": len(platform), "总部台账": len(hq),
                         "渠道出库单": len(channel), "门店核销单": len(store)}}
