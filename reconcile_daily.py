"""收款差异对账：渠道收款数据 vs 门店财务记账数据，逐笔核对出「收款差异表」。

这是对账能力的三个功能共用的一套核心（功能 1/2/3 都落到它身上）：
  功能1  每日自动生成 1000 条渠道收款 + 1000 条门店记账，核对出差异表（定时跑）
  功能2  用户手工导入两份 CSV，核对出差异表（模板校验：列标题不符即报错）
  功能3  从数据库（SQLite / MySQL）抓取两份数据，核对出差异表

业务语义（区别于 reconcile_job.py 的「订单对账」）：
  - 渠道收款：微信/支付宝/银联等收款渠道到账流水
  - 门店记账：门店财务在账套里记的收款
  - 差异 = 渠道收了但门店没记 / 门店记了但渠道没到 / 两边金额对不上 / 状态对不上

统一列标题（模板与差异表对外显示中文，内部仍用英文字段名）：
  支付流水号 pay_id      渠道侧唯一
  收款渠道   channel     微信/支付宝/银联/现金…
  门店       store       如 001/002…
  金额(元)   amount      数字
  支付时间   pay_time    YYYY-MM-DD HH:MM:SS
  状态       status      已支付/已退款/待确认…
导入时兼容旧版英文表头（pay_id/channel/...）。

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
import os
import random
import re
import sqlite3
import sys
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

BASE = Path(__file__).resolve().parent
OUTDIR = BASE / "reports"

# 差异单保留天数：默认 7 天，可用环境变量 RECONCILE_KEEP_DAYS 覆盖，上限 30 天。
KEEP_DAYS_MIN = 1
KEEP_DAYS_MAX = 30
KEEP_DAYS_DEFAULT = 7


def keep_days() -> int:
    """读保留天数配置：环境变量 RECONCILE_KEEP_DAYS，夹在 1~30 之间。"""
    raw = os.getenv("RECONCILE_KEEP_DAYS", str(KEEP_DAYS_DEFAULT))
    try:
        v = int(raw)
    except ValueError:
        return KEEP_DAYS_DEFAULT
    return max(KEEP_DAYS_MIN, min(KEEP_DAYS_MAX, v))

# 内部字段名（顺序即数据列顺序）；对外模板/差异表显示中文表头。
COLUMNS = ["pay_id", "channel", "store", "amount", "pay_time", "status"]
COLUMN_LABELS = {
    "pay_id": "支付流水号",
    "channel": "收款渠道",
    "store": "门店",
    "amount": "金额(元)",
    "pay_time": "支付时间",
    "status": "状态",
}
# 表头别名：新模板的中文表头 + 旧版英文表头 + 常见写法，导入时统一映射回 COLUMNS。
LABEL_ALIASES = {
    **{c: c for c in COLUMNS},                 # 旧版英文表头
    **{label: key for key, label in COLUMN_LABELS.items()},
    "金额": "amount", "金额元": "amount", "金额（元）": "amount",
    "流水号": "pay_id", "支付单号": "pay_id",
    "渠道": "channel", "收款方式": "channel",
    "门店编号": "store",
    "交易时间": "pay_time",
    "交易状态": "status",
}
DIFF_EXTRA_LABELS = {"diff_type": "差异类型", "delta": "差额(元)"}

# 收款渠道与门店池（生成数据用，脱敏虚构）
CHANNELS = ["微信", "支付宝", "银联", "现金"]
STORES = ["001", "002", "003", "004", "005"]
STATUSES = ["已支付", "已退款", "待确认"]

# ---------------------------------------------------------------- 演示数据注入（5B：20 条差异按类型分布）
# 目标分布：手续费 6 / 金额不明 3 / 单边账 7 / 跨天 2 / 状态 2 = 20 条。
# 分布按「差异类型」控制，不再是按比例随机——这样演示能稳定复现三类审批分流：
#   以渠道为准（手续费 6 + 渠道有门店无 4）、挂起核实（金额不明 3 + 门店有渠道无 3 + 跨天 2 + 状态 2）。
# 分钱级容差差异（自动核销）由规则表 A02 覆盖，真实导入出现时自动放行。
DIFF_PLAN = {
    "fee": 6,            # 手续费：门店多记，差额落在典型手续费值（渠道为准）
    "amount_unknown": 3,  # 金额不明：金额字段非法（挂起）
    "single": 7,         # 单边账：渠道有门店无 4 + 门店有渠道无 3
    "cross_day": 2,      # 跨天：支付时间不在同一天（挂起）
    "status": 2,         # 状态不符（挂起）
}
FEE_VALUES = [Decimal("0.50"), Decimal("1.00"), Decimal("1.50"),
              Decimal("2.00"), Decimal("2.50"), Decimal("3.00")]


class TemplateError(ValueError):
    """列标题不符合模板时抛出（功能2 用它报「数据不对」）。"""


def normalize_columns(fieldnames: list[str], source: str) -> list[str]:
    """校验列标题并映射回内部字段名（中文表头 / 旧英文表头都接受）。

    返回与传入列顺序一一对应的 COLUMNS 字段名列表；缺列 / 多列 / 错列名都报错，
    不静默放行。调用方按返回结果把每行 dict 的 key 换成内部字段名。
    """
    got = [str(c or "").strip() for c in fieldnames]
    mapped = [LABEL_ALIASES.get(c) for c in got]
    missing = [COLUMN_LABELS[c] for c in COLUMNS if c not in mapped]
    unknown = [c for c, m in zip(got, mapped) if m is None]
    if missing or unknown:
        parts = []
        if missing:
            parts.append(f"缺少列：{', '.join(missing)}")
        if unknown:
            parts.append(f"无法识别的列：{', '.join(unknown)}")
        expected = "、".join(COLUMN_LABELS[c] for c in COLUMNS)
        raise TemplateError(
            f"{source} 列标题不符合模板（应包含：{expected}；旧版英文表头也可）。"
            + "；".join(parts))
    if len(set(mapped)) != len(mapped):
        raise TemplateError(f"{source} 存在重复列标题，请检查。")
    return mapped


def validate_columns(fieldnames: list[str], source: str) -> None:
    """校验列标题是否符合模板（兼容中文表头与旧英文表头）。"""
    normalize_columns(fieldnames, source)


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
    """生成门店财务记账数据：绝大多数与渠道一致，按 DIFF_PLAN 注入 20 条差异（5B）。

    差异按「类型」精确注入（不是按比例随机），这样演示能稳定复现：
      手续费 6：门店金额 = 渠道金额 + 典型手续费值（渠道为准）
      金额不明 3：门店金额字段写成非法字符串（挂起）
      单边账 7：渠道有门店无 4（渠道为准补记）+ 门店有渠道无 3（挂起）
      跨天 2：门店 pay_time 改到相邻日期（挂起）
      状态 2：门店 status 改掉（挂起）
    注入用独立的下标集合，互不重叠，保证正好 20 条、类型清晰可解释。
    """
    rnd = random.Random(f"store-{day}")
    rows = [dict(r) for r in channel_rows[:n]]   # 先复制成一致

    idx = list(range(n))
    rnd.shuffle(idx)
    p = DIFF_PLAN
    cursor = 0

    def take(k):
        nonlocal cursor
        sel = idx[cursor:cursor + k]
        cursor += k
        return sel

    # 1) 手续费 6：门店金额 = 渠道金额 + 手续费典型值（门店多记）
    for i in take(p["fee"]):
        rows[i]["amount"] = f"{(Decimal(rows[i]['amount']) + rnd.choice(FEE_VALUES)):.2f}"

    # 2) 金额不明 3：门店金额写成非法字符串（不可解析）
    for i in take(p["amount_unknown"]):
        rows[i]["amount"] = rnd.choice(["N/A", "待确认", "-"])

    # 3) 单边账 7：渠道有门店无 4 + 门店有渠道无 3
    drop_idx = set(take(4))                     # 渠道有门店无：删门店侧
    extra = []                                  # 门店有渠道无：额外多记 3 条（不在渠道集合）
    for k in range(3):
        extra.append({
            "pay_id": f"PAY{day.replace('-', '')}{n + k + 1:04d}",
            "channel": rnd.choice(CHANNELS),
            "store": rnd.choice(STORES),
            "amount": f"{rnd.uniform(9.9, 1999.0):.2f}",
            "pay_time": f"{day} {rnd.randint(8, 21):02d}:{rnd.randint(0, 59):02d}:{rnd.randint(0, 59):02d}",
            "status": rnd.choice(STATUSES),
        })
    # 注意：这里不能用 take(3) 改现有行的 pay_id——那会同时造成「渠道侧原始单号失踪」，
    # 把「门店有渠道无」误判成「渠道有门店无」。门店多记必须是纯新增行。

    # 4) 跨天 2：门店支付时间改到相邻日期
    prev_day = (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
    for i in take(p["cross_day"]):
        t = rows[i]["pay_time"].split(" ", 1)[1] if " " in rows[i]["pay_time"] else "08:00:00"
        rows[i]["pay_time"] = f"{prev_day} {t}"

    # 5) 状态 2：门店状态改掉
    for i in take(p["status"]):
        others = [s for s in STATUSES if s != rows[i]["status"]]
        rows[i]["status"] = rnd.choice(others)

    for i in drop_idx:
        rows[i] = None                          # 标记删除（门店无）
    return [r for r in rows if r is not None] + extra


def parse_csv_text(text: str, source: str) -> tuple[list[dict], list[str]]:
    """解析 CSV 文本，返回 (内部字段名的行列表, 原始表头)。中文/英文表头都接受。"""
    import io
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None:
        raise TemplateError(f"{source} 是空文件，没有表头。")
    headers = [str(c or "").strip() for c in reader.fieldnames]
    keys = normalize_columns(headers, source)
    reader.fieldnames = keys          # 让后续每行的 key 统一为内部字段名
    rows = [dict(r) for r in reader]
    return rows, headers


def load_csv(path: Path, source: str) -> list[dict]:
    """读一份收款 CSV，校验模板后返回行列表（内部字段名）。"""
    if not path.exists():
        raise FileNotFoundError(f"{source} 文件不存在：{path}")
    rows, _ = parse_csv_text(path.read_text(encoding="utf-8-sig"), source)
    return rows


# ---------------------------------------------------------------- 行级数据校验（功能2 增强）

def validate_rows(rows: list[dict], source: str) -> list[str]:
    """行级数据校验：逐行检查字段合法性，返回错误清单（定位到行号）。

    校验规则：
      - pay_id 非空
      - amount 为正数（可解析且 >= 0，不允许负数 / 非法字符串）
      - pay_time 格式 YYYY-MM-DD HH:MM:SS（允许只有日期）
      - status 必须在白名单内
      - channel / store 非空
    返回空列表 = 全部合法。有错误时调用方拒绝整份数据（宁缺毋滥，不让脏数据进对账）。
    """
    errors: list[str] = []
    for i, row in enumerate(rows, 2):   # 第 1 行是表头
        pid = (row.get("pay_id") or "").strip()
        if not pid:
            errors.append(f"{source} 第 {i} 行：pay_id 为空")

        amt = (row.get("amount") or "").strip()
        try:
            if Decimal(amt) < 0:
                errors.append(f"{source} 第 {i} 行：金额不能为负数（{amt}）")
        except InvalidOperation:
            errors.append(f"{source} 第 {i} 行：金额不是合法数字（{amt}）")

        pt = (row.get("pay_time") or "").strip()
        if pt and not re.match(r"^\d{4}-\d{2}-\d{2}( \d{2}:\d{2}:\d{2})?$", pt):
            errors.append(f"{source} 第 {i} 行：支付时间格式不对（{pt}），应为 YYYY-MM-DD HH:MM:SS")

        st = (row.get("status") or "").strip()
        if st and st not in STATUSES:
            errors.append(f"{source} 第 {i} 行：状态不在白名单（{st}），可选：{'、'.join(STATUSES)}")

        if not (row.get("channel") or "").strip():
            errors.append(f"{source} 第 {i} 行：收款渠道为空")
        if not (row.get("store") or "").strip():
            errors.append(f"{source} 第 {i} 行：门店为空")
    return errors


def to_decimal(s: str) -> Decimal:
    try:
        return Decimal((s or "0").strip())
    except InvalidOperation:
        return Decimal("0")


def _strict_dec(s: str) -> Decimal | None:
    """严格解析金额：非法返回 None（用于识别「金额不明」差异）。"""
    try:
        v = Decimal((s or "").strip())
        return None if v < 0 else v
    except (InvalidOperation, ValueError):
        return None


def _day_part(pay_time: str) -> str:
    """取支付时间的日期部分（跨天判定用）。"""
    return (pay_time or "").strip().split(" ")[0]


def compare(channel_rows: list[dict], store_rows: list[dict]) -> dict:
    """逐笔核对，返回 {matched, diffs, stats}。金额差异 = 渠道 - 门店。

    差异类型：channel_only / store_only / amount / amount_unknown / status / cross_day。
    - amount_unknown：任一侧金额非法（无法判读），不套「按 0 计」，单列出来挂起。
    - cross_day：两侧支付时间不在同一自然日（归属日待定）。
    """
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
        else:
            ca, sa = _strict_dec(c["amount"]), _strict_dec(s["amount"])
            if ca is None or sa is None:
                # 金额不明：任一侧金额非法，单独列差异，交由人工核实（不擅自按 0 判）
                diffs.append({"type": "amount_unknown", "pay_id": pid, "channel": c, "store": s})
            elif ca != sa:
                delta = ca - sa
                diffs.append({"type": "amount", "pay_id": pid, "channel": c, "store": s,
                              "delta": delta})
            elif _day_part(c.get("pay_time", "")) != _day_part(s.get("pay_time", "")):
                diffs.append({"type": "cross_day", "pay_id": pid, "channel": c, "store": s})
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
    "amount_unknown": "金额不明",
    "status": "状态不一致",
    "cross_day": "支付时间跨天",
}


def _fmt(r: dict | None) -> str:
    if r is None:
        return "—"
    amt = _strict_dec(r.get("amount", ""))
    amt_s = f"{amt:.2f} 元" if amt is not None else f"金额不明({r.get('amount', '')})"
    return f"{r.get('channel')}/{r.get('store')}  {amt_s}  {r.get('status')}"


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
    """CSV 版差异表：中文列标题（同模板 + 差异类型 + 差额）。"""
    header = [COLUMN_LABELS[c] for c in COLUMNS]
    header += [DIFF_EXTRA_LABELS["diff_type"], DIFF_EXTRA_LABELS["delta"]]
    out = [",".join(header)]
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


def prune_old_reports(day: str) -> list[str]:
    """按保留天数清理过期的差异表文件（MD + CSV 配对删除）。

    只删文件名形如「收款差异表-YYYY-MM-DD.*」且日期早于保留窗口的文件，
    返回被删文件清单。保留天数取 keep_days()（默认 7，上限 30）。
    """
    keep = keep_days()
    cutoff = datetime.strptime(day, "%Y-%m-%d") - timedelta(days=keep)
    removed: list[str] = []
    if not OUTDIR.exists():
        return removed
    for f in sorted(OUTDIR.glob("收款差异表-*.md")):
        stem = f.stem.replace("收款差异表-", "")
        try:
            fday = datetime.strptime(stem, "%Y-%m-%d")
        except ValueError:
            continue                      # 非日期命名的文件不动
        if fday < cutoff:
            f.unlink(missing_ok=True)
            removed.append(str(f))
            for ext in (".csv", ".json", ".xlsx"):
                sibling = f.with_suffix(ext)
                if sibling.exists():
                    sibling.unlink(missing_ok=True)
                    removed.append(str(sibling))
    return removed


def write_reports(result: dict, day: str, channel_name: str, store_name: str) -> tuple[Path, Path]:
    """生成差异表 MD + CSV，并缓存原始 result 为 JSON（供 Excel 导出精确还原）。"""
    import json
    OUTDIR.mkdir(parents=True, exist_ok=True)
    md = OUTDIR / f"收款差异表-{day}.md"
    csvp = OUTDIR / f"收款差异表-{day}.csv"
    md.write_text(build_report_md(result, day, channel_name, store_name), encoding="utf-8")
    csvp.write_text(build_report_csv(result, day), encoding="utf-8")
    (OUTDIR / f"收款差异表-{day}.json").write_text(
        json.dumps(result, ensure_ascii=False, default=str), encoding="utf-8")
    prune_old_reports(day)               # 写新报告时顺带清理过期文件（保留 7 天，可配）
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
# 表名/字段名白名单：抓库时表名与列名都必须在此白名单内，否则拒绝——防 SQL 注入
# （表名/列名无法参数化，只能用白名单校验，杜绝用户拼进 SELECT 的任意内容）。
SAFE_TABLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SAFE_COLUMNS = frozenset(COLUMNS)


def _assert_safe_table(table: str) -> str:
    """校验表名：只允许字母/数字/下划线且不能以数字开头，拒绝即抛 ValueError。"""
    t = (table or "").strip()
    if not t or not SAFE_TABLE_RE.match(t):
        raise ValueError(f"非法表名：{table!r}（只允许字母/数字/下划线）")
    return t


def fetch_from_db(db_kind: str, db_url: str, channel_table: str, store_table: str) -> tuple[list[dict], list[dict]]:
    """从数据库抓取渠道/门店两张表，返回行列表。db_kind ∈ {sqlite, mysql}。

    安全：表名经白名单正则校验（防 SQL 注入）；列名固定取 COLUMNS 白名单；
    MySQL 连接只读（readonly=True + SET SESSION TRANSACTION READ ONLY），不写库。
    """
    col_sql = ", ".join(COLUMNS)            # 列名来自常量白名单，不接用户输入
    ct = _assert_safe_table(channel_table)
    st = _assert_safe_table(store_table)
    if db_kind == "sqlite":
        if db_url == ":memory:":
            raise ValueError("sqlite 不支持 :memory:，请给文件路径")
        conn = sqlite3.connect(f"file:{db_url}?mode=ro", uri=True)   # 只读打开，防误写
        conn.row_factory = sqlite3.Row
        try:
            ch = [dict(r) for r in conn.execute(f"SELECT {col_sql} FROM {ct}")]
            stt = [dict(r) for r in conn.execute(f"SELECT {col_sql} FROM {st}")]
        finally:
            conn.close()
        return ch, stt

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
                cur.execute("SET SESSION TRANSACTION READ ONLY")   # 只读事务，杜绝写库
                cur.execute(f"SELECT {col_sql} FROM {ct}")
                ch = list(cur.fetchall())
                cur.execute(f"SELECT {col_sql} FROM {st}")
                stt = list(cur.fetchall())
        finally:
            conn.close()
        return ch, stt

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


# ---------------------------------------------------------------- Excel（.xlsx）支持
# openpyxl 为可选依赖：未安装时 Excel 功能不可用，CSV 流程照常工作。

XLSX_SUFFIXES = (".xlsx", ".xlsm")


def is_excel(name: str) -> bool:
    """按文件名判断是否 Excel 上传。"""
    return str(name or "").lower().endswith(XLSX_SUFFIXES)


def _cell_to_str(v) -> str:
    """Excel 单元格值 -> 字符串（日期/时间按模板格式，数字去掉尾巴的 .0）。"""
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if hasattr(v, "strftime") and not isinstance(v, datetime):  # date
        return v.strftime("%Y-%m-%d")
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def read_xlsx_rows(data: bytes, source: str) -> list[dict]:
    """从 xlsx 字节流读取第一个工作表，返回 dict 行。

    表头定位：扫描前 10 行，取第一个含「支付流水号」（或旧版 pay_id）的行作表头。
    所有值统一转字符串，表头映射回内部字段名，复用 CSV 那套校验与对账逻辑。
    """
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise TemplateError("服务端未安装 openpyxl，无法解析 Excel；请改传 CSV 或联系运维") from exc
    import io
    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        ws = wb.worksheets[0]
        matrix = [[_cell_to_str(c) for c in row] for row in ws.iter_rows(values_only=True)]
        wb.close()
    except Exception as exc:  # noqa: BLE001
        raise TemplateError(f"{source} Excel 解析失败：{exc}") from exc
    header_idx = None
    for i, row in enumerate(matrix[:10]):
        mapped = [LABEL_ALIASES.get(str(c).strip()) for c in row]
        if "pay_id" in mapped and sum(1 for m in mapped if m in COLUMNS) >= 3:
            header_idx = i
            break
    if header_idx is None:
        raise TemplateError(f"{source} 找不到表头行（应有「支付流水号」列，旧版 pay_id 也可），请下载数据模板照着填")
    headers = [str(c).strip() for c in matrix[header_idx]]
    while headers and not headers[-1]:            # 忽略表头尾部空列
        headers.pop()
    keys = normalize_columns(headers, source)
    rows: list[dict] = []
    for row in matrix[header_idx + 1:]:
        if not any(str(c).strip() for c in row):   # 跳过空行
            continue
        rows.append({keys[j]: str(row[j]).strip() for j in range(min(len(keys), len(row)))})
    return rows


def build_template_xlsx() -> bytes:
    """生成 Excel 模板：两个数据 sheet（渠道收款 / 门店记账）+ 一个填写说明 sheet。

    数据 sheet 只有表头 + 一行示例（示例本身是合法数据，用户照着改即可），
    说明单独放第三个 sheet，避免被当成数据行导入。
    """
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
    except ImportError as exc:
        raise TemplateError("服务端未安装 openpyxl，无法生成 Excel 模板") from exc
    import io
    wb = Workbook()
    example = ["PAY202611290001", "微信", "001", 199.00, "2026-11-29 09:01:23", "已支付"]
    for idx, sheet_name in enumerate(("渠道收款", "门店记账")):
        ws = wb.active if idx == 0 else wb.create_sheet()
        ws.title = sheet_name
        ws.append([COLUMN_LABELS[c] for c in COLUMNS])
        ws.append(example)
        for cell in ws[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="4472C4")
            cell.alignment = Alignment(horizontal="center")
        for j, width in enumerate((22, 14, 12, 14, 24, 14), 1):
            ws.column_dimensions[chr(64 + j)].width = width
        ws.freeze_panes = "A2"
    notes = wb.create_sheet("填写说明")
    for line in (
        "1. 渠道收款、门店记账两个 sheet 各填一份数据；列标题为：支付流水号 / 收款渠道 / 门店 / 金额(元) / 支付时间 / 状态，不可改动、不可增删列。",
        "2. 金额(元) 填数字（如 199.00）；支付时间 格式 YYYY-MM-DD HH:MM:SS。",
        "3. 状态 限：已支付 / 已退款 / 待确认。",
        "4. 填好后请把两个 sheet 分别另存为两份 xlsx 文件上传（或只上传各自那份）。",
        "5. 也支持 CSV：列标题与这里一致，UTF-8 编码；旧版英文表头（pay_id 等）仍可导入。",
    ):
        notes.append([line])
    notes.column_dimensions["A"].width = 100
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_report_xlsx(result: dict, day: str) -> bytes:
    """把差异表导出为 Excel：汇总 sheet + 差异明细 sheet。"""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill
    except ImportError as exc:
        raise TemplateError("服务端未安装 openpyxl，无法导出 Excel 差异表") from exc
    import io
    wb = Workbook()
    ws = wb.active
    ws.title = "差异明细"
    headers = [COLUMN_LABELS[c] for c in COLUMNS]
    headers += [DIFF_EXTRA_LABELS["diff_type"], DIFF_EXTRA_LABELS["delta"]]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="4472C4")
    for d in result["diffs"]:
        r = d.get("channel") or d.get("store") or {}
        ws.append([
            d["pay_id"], r.get("channel", ""), r.get("store", ""), r.get("amount", ""),
            r.get("pay_time", ""), r.get("status", ""), DIFF_LABELS[d["type"]],
            d.get("delta") if d.get("delta") is not None else "",
        ])
    summary = wb.create_sheet("汇总")
    stats = result["stats"]
    summary.append(["对账日期", day])
    summary.append(["差异总数", stats.get("diff_total", 0)])
    summary.append(["", ""])
    summary.append(["差异类型", "笔数"])
    for cell in summary[4]:
        cell.font = Font(bold=True)
    by_type: dict[str, int] = {}
    for d in result["diffs"]:
        by_type[d["type"]] = by_type.get(d["type"], 0) + 1
    for t, cnt in sorted(by_type.items(), key=lambda kv: -kv[1]):
        summary.append([DIFF_LABELS.get(t, t), cnt])
    for j, width in enumerate((22, 14, 12, 14, 24, 14, 18, 12), 1):
        ws.column_dimensions[chr(64 + j)].width = width
    summary.column_dimensions["A"].width = 24
    summary.column_dimensions["B"].width = 14
    ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


if __name__ == "__main__":
    sys.exit(main())
