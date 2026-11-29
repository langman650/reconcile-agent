"""收款差异对账：渠道收款数据 vs 门店财务记账数据，逐笔核对出「收款差异表」。

这是对账能力的三个功能共用的一套核心（功能 1/2/3 都落到它身上）：
  功能1  每日自动生成 1000 条渠道收款 + 1000 条门店记账，核对出差异表（定时跑）
  功能2  用户手工导入两份 CSV，核对出差异表（模板校验：列标题不符即报错）
  功能3  从数据库（SQLite / MySQL）抓取两份数据，核对出差异表

业务语义（区别于 reconcile_job.py 的「订单对账」）：
  - 渠道收款：微信/支付宝/银联等收款渠道到账流水
  - 门店记账：门店财务在账套里记的收款
  - 差异 = 渠道收了但门店没记 / 门店记了但渠道没到 / 两边金额对不上 / 状态对不上

统一列标题（模板，功能2 校验它）：
  pay_id      支付流水号（渠道侧唯一）
  channel     收款渠道（微信/支付宝/银联/现金…）
  store       门店（如 001/002…）
  amount      金额（元）
  pay_time    支付时间（YYYY-MM-DD HH:MM:SS）
  status      状态（已支付/已退款/待确认…）

用法：
  python reconcile_daily.py                      # 生成今天的数据 + 对账 + 出报告
  python reconcile_daily.py --date 2026-11-29   # 指定日期
  python reconcile_daily.py --channel 渠道.csv --store 门店.csv   # 导入两份文件对账
  python reconcile_daily.py --from-db biz_data.db --channel-table ch --store-table st  # 抓库

输出：
  reports/收款差异表-YYYY-MM-DD.md    人读的 Markdown 报告
  reports/收款差异表-YYYY-MM-DD.csv   可二次加工的 CSV
退出码：0=全平  1=有差异  2=出错
"""
from __future__ import annotations

import argparse
import csv
import random
import sqlite3
import sys
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

BASE = Path(__file__).resolve().parent
OUTDIR = BASE / "reports"

# 统一列标题（模板）。顺序即 CSV 列顺序。
COLUMNS = ["pay_id", "channel", "store", "amount", "pay_time", "status"]

# 收款渠道与门店池（生成数据用，脱敏虚构）
CHANNELS = ["微信", "支付宝", "银联", "现金"]
STORES = ["001", "002", "003", "004", "005"]
STATUSES = ["已支付", "已退款", "待确认"]

# 差异注入比例：让生成的 1000+1000 里稳定出 20 条左右差异
DIFF_RATE_SINGLE = 0.01   # 单边账：渠道有门店无 / 门店有渠道无，各 1%
DIFF_RATE_AMOUNT = 0.005  # 金额不一致 0.5%
DIFF_RATE_STATUS = 0.005  # 状态不一致 0.5%


class TemplateError(ValueError):
    """列标题不符合模板时抛出（功能2 用它报「数据不对」）。"""


def validate_columns(fieldnames: list[str], source: str) -> None:
    """校验列标题是否符合模板。缺列 / 多列 / 错列名都报错，不静默放行。"""
    got = [c.strip() for c in fieldnames]
    missing = [c for c in COLUMNS if c not in got]
    unknown = [c for c in got if c not in COLUMNS]
    if missing or unknown:
        parts = []
        if missing:
            parts.append(f"缺少列：{', '.join(missing)}")
        if unknown:
            parts.append(f"无法识别的列：{', '.join(unknown)}")
        raise TemplateError(
            f"{source} 列标题不符合模板（应包含：{', '.join(COLUMNS)}）。" + "；".join(parts))
    if len(set(got)) != len(got):
        raise TemplateError(f"{source} 存在重复列标题，请检查。")


def gen_channel_data(day: str, n: int = 1000) -> list[dict]:
    """生成渠道收款数据（渠道侧视角，key 是 pay_id）。"""
    rnd = random.Random(f"channel-{day}")   # 按日期播种，同一天结果稳定可复现
    rows = []
    for i in range(1, n + 1):
        pay_id = f"PAY{day.replace('-', '')}{i:04d}"
        rows.append({
            "pay_id": pay_id,
            "channel": rnd.choice(CHANNELS),
            "store": rnd.choice(STORES),
            "amount": f"{rnd.uniform(9.9, 1999.0):.2f}",
            "pay_time": f"{day} {rnd.randint(8, 21):02d}:{rnd.randint(0, 59):02d}:{rnd.randint(0, 59):02d}",
            "status": rnd.choice(STATUSES),
        })
    return rows


def gen_store_data(day: str, channel_rows: list[dict], n: int = 1000) -> list[dict]:
    """生成门店财务记账数据：绝大多数与渠道一致，注入约 20 条差异。

    以渠道数据为基准复制，再按比例注入三类差异：
      - 单边账：渠道有门店无（删门店侧）/ 门店有渠道无（多记一条）
      - 金额不一致：门店侧金额改一点点
      - 状态不一致：门店侧状态改掉
    这样两份数据的 pay_id 集合大致对齐，差异可解释、可复现。
    """
    rnd = random.Random(f"store-{day}")
    rows = [dict(r) for r in channel_rows[:n]]   # 先复制成一致

    # 1) 渠道有、门店无：随机删掉约 DIFF_RATE_SINGLE 比例
    drop_idx = set(rnd.sample(range(n), max(1, int(n * DIFF_RATE_SINGLE))))
    # 2) 门店有、渠道无：额外多记几条（不在渠道集合里）
    extra = []
    for i in range(max(1, int(n * DIFF_RATE_SINGLE))):
        extra.append({
            "pay_id": f"PAY{day.replace('-', '')}{n + i + 1:04d}",
            "channel": rnd.choice(CHANNELS),
            "store": rnd.choice(STORES),
            "amount": f"{rnd.uniform(9.9, 1999.0):.2f}",
            "pay_time": f"{day} {rnd.randint(8, 21):02d}:{rnd.randint(0, 59):02d}:{rnd.randint(0, 59):02d}",
            "status": rnd.choice(STATUSES),
        })

    # 3) 金额不一致 + 4) 状态不一致：在保留的行上随机改
    amt_idx = set(rnd.sample(range(n), max(1, int(n * DIFF_RATE_AMOUNT))))
    sta_idx = set(rnd.sample(range(n), max(1, int(n * DIFF_RATE_STATUS))))
    for i in range(n):
        if i in drop_idx:
            rows[i] = None            # 标记删除（门店无）
            continue
        if i in amt_idx:
            delta = rnd.choice([Decimal("0.01"), Decimal("0.10"), Decimal("-0.50"), Decimal("10.00")])
            rows[i]["amount"] = f"{(Decimal(rows[i]['amount']) + delta):.2f}"
        if i in sta_idx:
            others = [s for s in STATUSES if s != rows[i]["status"]]
            rows[i]["status"] = rnd.choice(others)

    return [r for r in rows if r is not None] + extra


def load_csv(path: Path, source: str) -> list[dict]:
    """读一份收款 CSV，校验模板后返回行列表。"""
    if not path.exists():
        raise FileNotFoundError(f"{source} 文件不存在：{path}")
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None:
            raise TemplateError(f"{source} 是空文件，没有表头。")
        validate_columns(reader.fieldnames, source)
        rows = []
        for i, row in enumerate(reader, 2):
            rows.append(row)
    return rows


def to_decimal(s: str) -> Decimal:
    try:
        return Decimal((s or "0").strip())
    except InvalidOperation:
        return Decimal("0")


def compare(channel_rows: list[dict], store_rows: list[dict]) -> dict:
    """逐笔核对，返回 {matched, diffs, stats}。金额差异 = 渠道 - 门店。"""
    ch = {}
    for r in channel_rows:
        pid = (r.get("pay_id") or "").strip()
        if pid:
            ch.setdefault(pid, r)          # 重复 pay_id 以首条为准（与 reconcile_job 一致）
    st = {}
    for r in store_rows:
        pid = (r.get("pay_id") or "").strip()
        if pid:
            st.setdefault(pid, r)

    diffs = []
    matched = 0
    for pid in sorted(set(ch) | set(st)):
        c, s = ch.get(pid), st.get(pid)
        if c and not s:
            diffs.append({"type": "channel_only", "pay_id": pid, "channel": c, "store": None})
        elif s and not c:
            diffs.append({"type": "store_only", "pay_id": pid, "channel": None, "store": s})
        elif to_decimal(c["amount"]) != to_decimal(s["amount"]):
            delta = to_decimal(c["amount"]) - to_decimal(s["amount"])
            diffs.append({"type": "amount", "pay_id": pid, "channel": c, "store": s,
                          "delta": delta})
        elif (c.get("status") or "").strip() != (s.get("status") or "").strip():
            diffs.append({"type": "status", "pay_id": pid, "channel": c, "store": s})
        else:
            matched += 1

    stats = {
        "channel_total": len(ch),
        "store_total": len(st),
        "matched": matched,
        "diff_total": len(diffs),
    }
    return {"matched": matched, "diffs": diffs, "stats": stats}


DIFF_LABELS = {
    "channel_only": "渠道有、门店无",
    "store_only": "门店有、渠道无",
    "amount": "金额不一致",
    "status": "状态不一致",
}


def _fmt(r: dict | None) -> str:
    if r is None:
        return "—"
    return f"{r.get('channel')}/{r.get('store')}  {to_decimal(r['amount']):.2f} 元  {r.get('status')}"


def build_report_md(result: dict, day: str, channel_name: str, store_name: str) -> str:
    stats = result["stats"]
    lines = [
        f"# 收款差异表 · {day}",
        "",
        f"- 生成时间：{datetime.now():%Y-%m-%d %H:%M:%S}",
        f"- 渠道收款：`{channel_name}`（{stats['channel_total']} 笔）",
        f"- 门店记账：`{store_name}`（{stats['store_total']} 笔）",
        f"- 核对结果：**平账 {stats['matched']} 笔，差异 {stats['diff_total']} 笔**",
        "",
    ]
    if not result["diffs"]:
        lines += ["全部平账，无差异。", ""]
        return "\n".join(lines)

    lines += ["## 差异汇总", "", "| 差异类型 | 笔数 |", "|---|---|"]
    by_type: dict[str, list] = {}
    for d in result["diffs"]:
        by_type.setdefault(d["type"], []).append(d)
    for t, ds in sorted(by_type.items(), key=lambda kv: -len(kv[1])):
        lines.append(f"| {DIFF_LABELS[t]} | {len(ds)} |")
    lines.append("")

    lines += ["## 差异明细", ""]
    lines.append("| 支付流水号 | 差异类型 | 渠道收款 | 门店记账 | 差额(渠道-门店) |")
    lines.append("|---|---|---|---|---|")
    for d in result["diffs"]:
        pid = d["pay_id"]
        label = DIFF_LABELS[d["type"]]
        if d["type"] == "channel_only":
            ch, st, delta = _fmt(d["channel"]), "—", "—"
        elif d["type"] == "store_only":
            ch, st, delta = "—", _fmt(d["store"]), "—"
        elif d["type"] == "amount":
            ch, st = _fmt(d["channel"]), _fmt(d["store"])
            delta = f"{d['delta']:+.2f} 元"
        else:
            ch, st, delta = _fmt(d["channel"]), _fmt(d["store"]), "—"
        lines.append(f"| {pid} | {label} | {ch} | {st} | {delta} |")
    lines.append("")
    return "\n".join(lines)


def build_report_csv(result: dict, day: str) -> str:
    """CSV 版差异表：列标题同模板 + 差异类型 + 差额。"""
    out = ["pay_id,channel,store,amount,pay_time,status,diff_type,delta"]
    for d in result["diffs"]:
        pid = d["pay_id"]
        r = d.get("channel") or d.get("store") or {}
        base = [
            pid,
            r.get("channel", ""),
            r.get("store", ""),
            r.get("amount", ""),
            r.get("pay_time", ""),
            r.get("status", ""),
            DIFF_LABELS[d["type"]],
            f"{d['delta']}" if d.get("delta") is not None else "",
        ]
        out.append(",".join('"' + str(x).replace('"', '""') + '"' for x in base))
    return "\n".join(out) + "\n"


def write_reports(result: dict, day: str, channel_name: str, store_name: str) -> tuple[Path, Path]:
    OUTDIR.mkdir(parents=True, exist_ok=True)
    md = OUTDIR / f"收款差异表-{day}.md"
    csvp = OUTDIR / f"收款差异表-{day}.csv"
    md.write_text(build_report_md(result, day, channel_name, store_name), encoding="utf-8")
    csvp.write_text(build_report_csv(result, day), encoding="utf-8")
    return md, csvp


def run_from_rows(channel_rows: list[dict], store_rows: list[dict],
                  day: str, channel_name: str = "渠道收款", store_name: str = "门店记账") -> int:
    result = compare(channel_rows, store_rows)
    print(f"平账 {result['matched']} 笔，差异 {result['stats']['diff_total']} 笔")
    md, csvp = write_reports(result, day, channel_name, store_name)
    print(f"差异表已生成：{md}")
    print(f"差异表已生成：{csvp}")
    return 1 if result["diffs"] else 0


# ---------------------------------------------------------------- 功能1：自动生成
def run_generate(day: str) -> int:
    channel_rows = gen_channel_data(day, 1000)
    store_rows = gen_store_data(day, channel_rows, 1000)
    return run_from_rows(channel_rows, store_rows, day,
                         channel_name=f"渠道收款(自动生成)", store_name=f"门店记账(自动生成)")


# ---------------------------------------------------------------- 功能3：抓数据库
def fetch_from_db(db_kind: str, db_url: str, channel_table: str, store_table: str) -> tuple[list[dict], list[dict]]:
    """从数据库抓取渠道/门店两张表，返回行列表。db_kind ∈ {sqlite, mysql}。"""
    col_sql = ", ".join(COLUMNS)
    if db_kind == "sqlite":
        conn = sqlite3.connect(db_url)
        conn.row_factory = sqlite3.Row
        try:
            ch = [dict(r) for r in conn.execute(f"SELECT {col_sql} FROM {channel_table}")]
            st = [dict(r) for r in conn.execute(f"SELECT {col_sql} FROM {store_table}")]
        finally:
            conn.close()
        return ch, st

    if db_kind == "mysql":
        try:
            import pymysql  # 可选依赖，未装则报错引导
        except ImportError as exc:
            raise RuntimeError("抓 MySQL 需要 pymysql（pip install pymysql）") from exc
        # db_url 形如 mysql://user:pass@host:port/dbname
        import urllib.parse
        p = urllib.parse.urlparse(db_url)
        conn = pymysql.connect(
            host=p.hostname, port=p.port or 3306, user=p.username,
            password=p.password, database=p.path.lstrip("/"),
            charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor)
        try:
            with conn.cursor() as cur:
                cur.execute(f"SELECT {col_sql} FROM {channel_table}")
                ch = list(cur.fetchall())
                cur.execute(f"SELECT {col_sql} FROM {store_table}")
                st = list(cur.fetchall())
        finally:
            conn.close()
        return ch, st

    raise ValueError(f"未知数据库类型：{db_kind}（支持 sqlite / mysql）")


def main() -> int:
    ap = argparse.ArgumentParser(description="收款差异对账：自动生成 / 导入 CSV / 抓数据库")
    ap.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"),
                    help="对账日期（默认今天，格式 YYYY-MM-DD）")
    ap.add_argument("--channel", help="渠道收款 CSV（功能2）")
    ap.add_argument("--store", help="门店记账 CSV（功能2）")
    ap.add_argument("--from-db", help="数据库类型 sqlite/mysql（功能3）")
    ap.add_argument("--db-url", help="数据库连接（sqlite 填文件路径；mysql 填 mysql://user:pass@host:port/db）")
    ap.add_argument("--channel-table", default="channel_pay", help="渠道收款表名")
    ap.add_argument("--store-table", default="store_pay", help="门店记账表名")
    args = ap.parse_args()

    day = args.date

    # 功能3：抓数据库
    if args.from_db:
        if not args.db_url:
            print("[error] --from-db 需要 --db-url", file=sys.stderr)
            return 2
        try:
            ch, st = fetch_from_db(args.from_db, args.db_url, args.channel_table, args.store_table)
        except Exception as exc:  # noqa: BLE001
            print(f"[error] 抓库失败：{exc}", file=sys.stderr)
            return 2
        return run_from_rows(ch, st, day,
                             channel_name=f"数据库.{args.channel_table}",
                             store_name=f"数据库.{args.store_table}")

    # 功能2：导入两份 CSV
    if args.channel and args.store:
        try:
            ch = load_csv(Path(args.channel), "渠道收款")
            st = load_csv(Path(args.store), "门店记账")
        except (FileNotFoundError, TemplateError) as exc:
            print(f"[error] {exc}", file=sys.stderr)
            return 2
        return run_from_rows(ch, st, day,
                             channel_name=Path(args.channel).name,
                             store_name=Path(args.store).name)

    # 功能1：自动生成
    return run_generate(day)


if __name__ == "__main__":
    sys.exit(main())
