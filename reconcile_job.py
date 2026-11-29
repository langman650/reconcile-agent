"""定时对账 + 差异报告：渠道账单 vs 平台账单逐笔比对，差异自动附规则解释。

定位：把规则问答从「等人来问的 chat box」变成「业务流程里的一环」——
对账出差异时，每条差异自动调用 ask.py 附上规则依据，报告直接给人审批，
人不需要开口提问。这是规则库的第一个业务嵌入点。

用法：
    python reconcile_job.py                          # 跑 bills/ 下的示例数据
    python reconcile_job.py 渠道.csv 平台.csv         # 指定两份账单
    python reconcile_job.py --no-rules               # 只比对，不附规则解释
    python reconcile_job.py --outdir reports/        # 指定报告输出目录

退出码：0=全平  1=有差异（供调度器告警）  2=运行出错
差异类型：单边账（渠道/平台各有其一）、金额不一致、状态不一致。
CSV 约定列：order_id, pay_time, amount, status（真实接入需先适配列名，
在 load_bill() 里改一个 read_columns 映射即可，比对逻辑不动）。
"""
import argparse
import csv
import re
import sys
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

BASE = Path(__file__).resolve().parent
DEFAULT_CHANNEL = BASE / "bills" / "channel-20261124.csv"
DEFAULT_PLATFORM = BASE / "bills" / "platform-20261124.csv"
DEFAULT_OUTDIR = BASE / "reports"

# 差异类型 -> 拿去问规则库的问题。问法刻意贴合 rules.md 措辞（与 verify.py
# 验收过的句子同构），保证检索稳稳命中对应条款，不走向量兜底。
RULE_QUESTIONS = {
    # 单边账两句刻意用 verify.py 验收过的原句——换更长的描述性问法会被概念闸门
    # 误拦（「渠道有账平台没有」里的字不在条款正文里，字面覆盖不达标），得不偿失
    "single_channel": "单边账怎么处理？",
    "single_platform": "单边账怎么处理？",
    "amount_small": "对账差几分钱要调账吗？",      # 差额 < 1 元
    "amount_large": "对账有哪些差异类型？",        # 差额 >= 1 元
    "status_mismatch": "三本账怎么对账，只核支付状态够吗？",
}
DIFF_LABELS = {
    "single_channel": "单边账（渠道有、平台无）",
    "single_platform": "单边账（平台有、渠道无）",
    "amount_small": "金额不一致（小额）",
    "amount_large": "金额不一致（大额）",
    "status_mismatch": "状态不一致",
}


def load_bill(path: Path) -> dict[str, dict]:
    """读一份账单 CSV，返回 {order_id: 行}。重复单号以首条为准并告警。"""
    if not path.exists():
        raise FileNotFoundError(f"账单不存在：{path}")
    bills: dict[str, dict] = {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        for i, row in enumerate(csv.DictReader(f), 2):  # 第 1 行是表头，数据从第 2 行
            oid = (row.get("order_id") or "").strip()
            if not oid:
                print(f"[warn] {path.name} 第 {i} 行缺 order_id，跳过", file=sys.stderr)
                continue
            try:
                row["amount"] = Decimal((row.get("amount") or "0").strip())
            except InvalidOperation:
                print(f"[warn] {path.name} 第 {i} 行金额格式错（{row.get('amount')}），按 0 计", file=sys.stderr)
                row["amount"] = Decimal("0")
            row["status"] = (row.get("status") or "").strip()
            if oid in bills:
                print(f"[warn] {path.name} 第 {i} 行订单 {oid} 重复，以首条为准", file=sys.stderr)
                continue
            bills[oid] = row
    return bills


def compare(channel: dict[str, dict], platform: dict[str, dict]) -> dict:
    """逐笔比对，返回 {matched: 笔数, diffs: [差异条目]}。金额差异 = 渠道 - 平台。"""
    diffs = []
    matched = 0
    for oid in sorted(set(channel) | set(platform)):
        c, p = channel.get(oid), platform.get(oid)
        if c and not p:
            diffs.append({"type": "single_channel", "order_id": oid, "channel": c, "platform": None})
        elif p and not c:
            diffs.append({"type": "single_platform", "order_id": oid, "channel": None, "platform": p})
        elif not c:      # 不可能，防御
            continue
        elif c["amount"] != p["amount"]:
            delta = c["amount"] - p["amount"]
            kind = "amount_small" if abs(delta) < Decimal("1") else "amount_large"
            diffs.append({"type": kind, "order_id": oid, "channel": c, "platform": p,
                          "delta": delta})
        elif c["status"] != p["status"]:
            diffs.append({"type": "status_mismatch", "order_id": oid, "channel": c, "platform": p})
        else:
            matched += 1
    return {"matched": matched, "diffs": diffs}


def attach_rules(diffs: list[dict], index) -> None:
    """给每条差异附上规则解释。问答回答失败不阻断对账：报告里如实标注。"""
    for d in diffs:
        q = RULE_QUESTIONS[d["type"]]
        try:
            r = ask.ask(q, index, offline=True)   # 抽取式：不调模型、不写缓存、确定性输出
            hit = r["hits"][0] if r["hits"] else None
            d["question"] = q
            d["answer"] = r.get("answer") or (hit["text"] if hit else "")
            d["ref"] = {"no": hit["no"], "title": hit["title"], "score": hit["score"],
                        "text": hit.get("text", "")} if hit else None
        except Exception as exc:  # noqa: BLE001  规则解释挂了不能影响差异清单本身
            print(f"[warn] 订单 {d['order_id']} 附规则解释失败（{exc}）", file=sys.stderr)
            d["question"], d["answer"], d["ref"] = q, "", None


def _fmt(row: dict | None, amount_key: str = "amount") -> str:
    if row is None:
        return "—"
    return f"{row['amount']:.2f} 元 / {row['status'] or '状态未知'}"


def build_report(result: dict, channel_path: Path, platform_path: Path) -> str:
    """生成 Markdown 差异报告。差异按类型聚合排序，每条带规则解释与条款原文。"""
    now = datetime.now()
    lines = [
        "# 对账差异报告",
        "",
        f"- 生成时间：{now:%Y-%m-%d %H:%M:%S}",
        f"- 渠道账单：`{channel_path.name}`（{result['matched'] + sum(1 for d in result['diffs'] if d['channel'])} 笔）",
        f"- 平台账单：`{platform_path.name}`（{result['matched'] + sum(1 for d in result['diffs'] if d['platform'])} 笔）",
        f"- 核对结果：**平账 {result['matched']} 笔，差异 {len(result['diffs'])} 笔**",
        "",
    ]
    if not result["diffs"]:
        lines += ["全部平账，无差异。", ""]
        return "\n".join(lines)

    lines += ["## 差异汇总", "", "| 差异类型 | 笔数 |", "|---|---|"]
    by_type: dict[str, list[dict]] = {}
    for d in result["diffs"]:
        by_type.setdefault(d["type"], []).append(d)
    for t, ds in sorted(by_type.items(), key=lambda kv: -len(kv[1])):
        lines.append(f"| {DIFF_LABELS[t]} | {len(ds)} |")
    lines.append("")

    for t, ds in by_type.items():
        lines += [f"## {DIFF_LABELS[t]}（{len(ds)} 笔）", ""]
        for d in ds:
            lines.append(f"### 订单 {d['order_id']}")
            lines.append("")
            if d["type"].startswith("single"):
                side = "渠道" if d["type"] == "single_channel" else "平台"
                other = "平台" if side == "渠道" else "渠道"
                lines.append(f"- {side}账单：{_fmt(d['channel'] if side == '渠道' else d['platform'])}")
                lines.append(f"- {other}账单：无此单")
            else:
                lines.append(f"- 渠道账单：{_fmt(d['channel'])}")
                lines.append(f"- 平台账单：{_fmt(d['platform'])}")
                if "delta" in d:
                    lines.append(f"- 金额差额（渠道-平台）：**{d['delta']:.2f} 元**")
            if d.get("answer"):
                # 抽取式答案自带一行「依据：Rxx」，与下面要追加的规范依据行重复，先剥掉
                ans = re.sub(r"\n?依据[:：][^\n]*$", "", d["answer"]).strip()
                lines += ["", "**规则解释**", "", ans]
            else:
                lines += ["", "（规则解释生成失败，请人工查看规则库）"]
            ref = d.get("ref")
            if ref:
                lines += ["", f"依据：{ref['no']} {ref['title']}（检索得分 {ref['score']:.3f}）"]
            lines.append("")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="渠道 vs 平台定时对账，差异自动附规则解释")
    ap.add_argument("channel", nargs="?", default=str(DEFAULT_CHANNEL), help="渠道账单 CSV")
    ap.add_argument("platform", nargs="?", default=str(DEFAULT_PLATFORM), help="平台账单 CSV")
    ap.add_argument("--outdir", default=str(DEFAULT_OUTDIR), help="报告输出目录")
    ap.add_argument("--no-rules", action="store_true", help="只比对，不调规则问答（最快）")
    args = ap.parse_args()

    channel_path, platform_path = Path(args.channel), Path(args.platform)
    try:
        channel = load_bill(channel_path)
        platform = load_bill(platform_path)
    except (OSError, FileNotFoundError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2

    result = compare(channel, platform)
    print(f"平账 {result['matched']} 笔，差异 {len(result['diffs'])} 笔")

    if result["diffs"] and not args.no_rules:
        global ask
        import ask  # 延迟导入：--no-rules 时完全不动规则库，秒级跑完
        index = ask.RuleIndex(ask.load_rules(ask.RULES_PATH), ask.RULES_PATH)
        attach_rules(result["diffs"], index)

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    report = outdir / f"reconcile-{datetime.now():%Y%m%d-%H%M%S}.md"
    report.write_text(build_report(result, channel_path, platform_path), encoding="utf-8")
    print(f"报告已生成：{report}")

    # 退出码给调度器用：有差异返回 1，方便挂告警；文件/参数错误才是 2
    return 1 if result["diffs"] else 0


if __name__ == "__main__":
    sys.exit(main())
