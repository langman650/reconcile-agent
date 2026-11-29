"""造样例业务数据（SQLite）：给「业务规则问答」补上「查真实数据」的能力。

对标商业智能体的场景：物料（裸铜线）、库存、订单（含历史单价）。
数据全部脱敏虚构，只用于演示「智能体能查数、能带出业务事实」，不接真实 ERP。

三张表：
  material   物料主数据：编码、名称、规格、单位、加工费单价口径
  inventory  库存：物料编码、结存数量(kg)、最近一次变动
  orders     订单：单号、客户、物料、数量、含税单价、下单日期

用法：python seed_biz_data.py   # 幂等，重复跑先清空重建
"""
import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / "biz_data.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS material (
    code        TEXT PRIMARY KEY,   -- 物料编码，如 81015001
    name        TEXT NOT NULL,      -- 物料名称
    spec        TEXT,               -- 规格
    unit        TEXT NOT NULL,      -- 单位
    price_mode  TEXT                -- 计价口径说明
);
CREATE TABLE IF NOT EXISTS inventory (
    code        TEXT PRIMARY KEY,   -- 物料编码
    qty_kg      REAL NOT NULL,      -- 结存数量（kg）
    last_moved  TEXT,               -- 最近一次账面动作
    updated_at  TEXT
);
CREATE TABLE IF NOT EXISTS orders (
    order_no    TEXT PRIMARY KEY,   -- 销售发货单号，如 XF2611020002
    customer    TEXT NOT NULL,      -- 客户编号
    material    TEXT NOT NULL,      -- 物料编码
    qty_kg      REAL NOT NULL,      -- 数量（kg）
    unit_price  REAL NOT NULL,      -- 含税单价（元/kg）
    order_date  TEXT NOT NULL
);
"""

# 样例数据：参考某商业系统的物料编码习惯 81015001(0.15裸铜)、81018001(0.18裸铜)、C001 客户、1.80 元/kg
MATERIALS = [
    ("81015001", "0.15裸铜线", "0.15mm", "kg", "客户供铜，按加工费 1.80 元/kg 含税计价"),
    ("81018001", "0.18裸铜线", "0.18mm", "kg", "客户供铜，按加工费 1.80 元/kg 含税计价"),
    ("81012001", "0.12裸铜线", "0.12mm", "kg", "客户供铜，按加工费 2.00 元/kg 含税计价"),
]

INVENTORY = [
    ("81015001", 5000.0, "2026-11-02 销售发货 XF2611020002 出库 2000kg", "2026-11-08"),
    ("81018001", 0.0,    "2026-11-02 销售发货 XF2611020002 等出库，结存清零", "2026-11-08"),
    ("81012001", 1200.0, "2026-11-05 生产入库 1200kg", "2026-11-08"),
]

ORDERS = [
    ("C00126101901", "C001", "81015001", 2000.0, 1.80, "2026-10-19"),
    ("XF2611020002", "C001", "81015001", 2000.0, 1.80, "2026-11-02"),
    ("XF2611020003", "C002", "81018001", 1000.0, 1.80, "2026-11-02"),
]


def main() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(SCHEMA)
    conn.execute("DELETE FROM material")
    conn.execute("DELETE FROM inventory")
    conn.execute("DELETE FROM orders")
    conn.executemany(
        "INSERT INTO material (code, name, spec, unit, price_mode) VALUES (?,?,?,?,?)",
        MATERIALS,
    )
    conn.executemany(
        "INSERT INTO inventory (code, qty_kg, last_moved, updated_at) VALUES (?,?,?,?)",
        INVENTORY,
    )
    conn.executemany(
        "INSERT INTO orders (order_no, customer, material, qty_kg, unit_price, order_date) "
        "VALUES (?,?,?,?,?,?)",
        ORDERS,
    )
    conn.commit()
    conn.close()
    print(f"样例数据已写入 {DB_PATH}：物料 {len(MATERIALS)} 条 / 库存 {len(INVENTORY)} 条 / 订单 {len(ORDERS)} 条")


if __name__ == "__main__":
    main()
