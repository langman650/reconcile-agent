"""业务数据查询模块：给问答补上「查真实数据」的能力（对标商业智能体的查库动作）。

只读查询，绝不写库——「查」和「写」是两道不同的安全边界，「写」要单独设计
审批 + 快照护栏（见 README 待办），本模块只管把数据读出来、结构化返回。

纯标准库 sqlite3，被 MCP server（tool_query_data）与 webapp（/api/query）复用。

查询语义（通过 keyword 反查）：
  - 库存：报「结存 kg」「最近一次变动」，0 结存会明确说「无货可发」
  - 物料：报名称/规格/单位/计价口径
  - 订单：报历史订单的客户、数量、含税单价（供「上次单价多少」这类问题）
"""
import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / "biz_data.db"


def _norm(s: str) -> str:
    """查询词容错：用户常把「裸铜」打成「棵铜」，先归一化再查库。"""
    return (s or "").strip().replace("棵铜", "裸铜")


def _conn() -> sqlite3.Connection:
    if not DB_PATH.exists():
        raise FileNotFoundError(f"业务数据库不存在：{DB_PATH}（先跑 python seed_biz_data.py）")
    return sqlite3.connect(DB_PATH)


def _rows(sql: str, params: tuple = ()) -> list[dict]:
    """查多行，返回 dict 列表，键为列名。"""
    with _conn() as c:
        c.row_factory = sqlite3.Row
        return [dict(r) for r in c.execute(sql, params)]


def _by_code(code: str) -> dict | None:
    """按物料编码精确取物料 + 库存（联表），找不到返回 None。"""
    code = _norm(code)
    if not code:
        return None
    rows = _rows(
        "SELECT m.*, i.qty_kg, i.last_moved, i.updated_at "
        "FROM material m LEFT JOIN inventory i ON m.code = i.code WHERE m.code = ?",
        (code,),
    )
    return rows[0] if rows else None


def _by_name(name: str) -> list[dict]:
    """按物料名称模糊匹配（如「0.15裸铜」）。"""
    name = _norm(name)
    if not name:
        return []
    return _rows(
        "SELECT m.*, i.qty_kg, i.last_moved, i.updated_at "
        "FROM material m LEFT JOIN inventory i ON m.code = i.code "
        "WHERE m.name LIKE ? OR m.spec LIKE ?",
        (f"%{name}%", f"%{name}%"),
    )


def query_inventory(code: str = "", name: str = "") -> dict:
    """查库存：优先按编码精确查，否则按名称模糊查。"""
    item = _by_code(code) if code else None
    if item is None and name:
        items = _by_name(name)
        item = items[0] if items else None
    if item is None:
        return {"ok": False, "found": False,
                "message": f"未找到物料：{code or name}（可查物料名如「0.15裸铜」）"}
    qty = item.get("qty_kg")
    qty_txt = "无货可发（结存 0）" if qty in (None, 0) else f"{qty:g} {item['unit']}"
    return {"ok": True, "found": True, "code": item["code"], "name": item["name"],
            "spec": item.get("spec", ""), "unit": item["unit"],
            "qty_kg": qty, "qty_text": qty_txt,
            "last_moved": item.get("last_moved", ""),
            "price_mode": item.get("price_mode", "")}


def query_material(code: str = "", name: str = "") -> dict:
    """查物料主数据（名称/规格/单位/计价口径）。

    名称模糊匹配到多个物料时（如只说「裸铜线」，账套里有 0.12/0.15/0.18 三种），
    如实返回全部候选，不擅自挑一个当答案——挑错规格的口径比拒答更糟。
    """
    item = _by_code(code) if code else None
    if item is None and name:
        items = _by_name(name)
        if len(items) > 1:
            return {"ok": True, "found": True, "ambiguous": True, "count": len(items),
                    "name": items[0]["name"],
                    "candidates": [{"code": it["code"], "name": it["name"],
                                    "spec": it.get("spec", ""), "unit": it["unit"],
                                    "price_mode": it.get("price_mode", "")}
                                   for it in items],
                    "message": f"「{name}」匹配到 {len(items)} 个物料，请按规格或编码确认"}
        item = items[0] if items else None
    if item is None:
        return {"ok": False, "found": False, "message": f"未找到物料：{code or name}"}
    return {"ok": True, "found": True, "code": item["code"], "name": item["name"],
            "spec": item.get("spec", ""), "unit": item["unit"],
            "price_mode": item.get("price_mode", "")}


def query_order(customer: str = "", material: str = "", order_no: str = "") -> dict:
    """查历史订单：按订单号精确查，或按客户 / 物料过滤，返回最近单价供「上次单价多少」这类问题。"""
    conds, params = [], []
    order_no, customer, material = _norm(order_no), _norm(customer), _norm(material)
    if order_no:
        conds.append("order_no = ?")
        params.append(order_no)
    if customer:
        conds.append("customer = ?")
        params.append(customer)
    if material:
        conds.append("material = ?")
        params.append(material)
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    rows = _rows(
        f"SELECT order_no, customer, material, qty_kg, unit_price, order_date "
        f"FROM orders{where} ORDER BY order_date DESC", tuple(params))
    if not rows:
        return {"ok": False, "found": False,
                "message": f"无历史订单：订单号={order_no or '—'} 客户={customer or '—'} 物料={material or '—'}"}
    latest = rows[0]
    return {"ok": True, "found": True, "count": len(rows),
            "latest": latest,
            "latest_price": latest["unit_price"],
            "history": rows}


def query_data(kind: str, **kw) -> dict:
    """统一入口：kind ∈ {inventory, material, order}，其余按关键字透传。"""
    if kind == "inventory":
        return query_inventory(kw.get("code", ""), kw.get("name", ""))
    if kind == "material":
        return query_material(kw.get("code", ""), kw.get("name", ""))
    if kind == "order":
        return query_order(kw.get("customer", ""), kw.get("material", ""),
                           kw.get("order_no", ""))
    raise ValueError(f"未知查询类型：{kind}（支持 inventory / material / order）")


if __name__ == "__main__":
    import json
    print("库存(0.18裸铜):", json.dumps(query_inventory(name="0.18裸铜"), ensure_ascii=False))
    print("物料(81015001):", json.dumps(query_material(code="81015001"), ensure_ascii=False))
    print("订单(C001):", json.dumps(query_order(customer="C001"), ensure_ascii=False))
