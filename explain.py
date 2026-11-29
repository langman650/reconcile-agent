"""差异报告 → 规则诊断。

把对账差异逐笔映射到 rules.md 的条款，给出处置建议 + 引用。
与 ask.py 的分工：ask 回答「规则怎么规定的」，explain 回答「这笔账该怎么办」。

用法：
    python explain.py                          # 读默认 diff_report.xlsx
    python explain.py --xlsx <路径>            # 指定报告
    python explain.py --debug                  # 打印每笔的检索分数

依赖：读 xlsx 需要 openpyxl（仅本脚本；ask.py / verify.py 仍零依赖）。
"""

from __future__ import annotations

import argparse
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

import ask

DEFAULT_XLSX = Path(r"E:\<内部代码仓库>\co\recon-demo\diff_report.xlsx")

# R08：单笔差异绝对值不超过 1 元视为分位精度差异，超过 1 元必须人工复核
TOLERANCE = Decimal("1.00")

# 差异类型 → 检索用的问题（复用 ask.py 的 BM25，规则改了不用改这里）
TYPE_QUERY = {
    "金额不符": "对账金额差异多少元需要人工复核",
    "状态不符": "渠道状态与账务状态不一致怎么处理",
    "单边账-仅渠道": "渠道有流水账务没有记录怎么处理",
    "单边账-仅账务": "账务有记录渠道没有流水怎么处理",
}

# 规则里写死了动作的类型：差异类型 -> (依据条款, 处置)
FIXED_ACTION = {
    "单边账-仅渠道": ("R10", "挂账待查，3 个工作日内查明原因；不得直接确认收入"),
    "单边账-仅账务": ("R10", "24 小时内联系渠道核实，确认未收到的冲销账务"),
    "状态不符": ("R14", "以渠道终态为准，30 分钟内未同步的自动补记；渠道成功、账务失败的冲销后"
                        "按渠道重新入账，保留两次凭证关联"),
}

# 需要额外说明适用情形的类型（避免和相邻条款混淆）
FIXED_WHY = {
    "状态不符": "双方均有记录、仅状态不一致（一方完全无记录才算单边账，走 R10）",
}

# 规则尚未覆盖的类型：检索会给最接近条款，但不能当作依据。
# 当前为空——「状态不符」已由 R14 覆盖；新增未覆盖类型时填这里。
UNCOVERED_NOTE: dict[str, str] = {}


def disp(s: str) -> int:
    return sum(2 if ord(c) > 0x2E80 else 1 for c in s)


def pad(s: str, width: int) -> str:
    return s + " " * max(0, width - disp(s))


def to_dec(v) -> Decimal | None:
    if v is None or v == "":
        return None
    try:
        return Decimal(str(v)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None


def load_diffs(path: Path) -> list[dict]:
    try:
        import openpyxl
    except ImportError:
        print("[FAIL] 需要 openpyxl 读 xlsx：python -m pip install openpyxl", file=sys.stderr)
        raise SystemExit(1)
    if not path.exists():
        print(f"[FAIL] 找不到 {path}", file=sys.stderr)
        raise SystemExit(1)

    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb["差异明细"] if "差异明细" in wb.sheetnames else wb.active
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return []
    head = [str(h).strip() if h else "" for h in rows[0]]
    idx = {h: i for i, h in enumerate(head)}
    need = {"差异类型", "订单号", "渠道金额", "账务金额"}
    missing = need - set(idx)
    if missing:
        print(f"[FAIL] 表头缺列：{', '.join(sorted(missing))}（实际表头：{head}）", file=sys.stderr)
        raise SystemExit(1)
    out = []
    for r in rows[1:]:
        if not r or not r[idx["订单号"]]:
            continue
        out.append({
            "type": str(r[idx["差异类型"]] or "").strip(),
            "order": str(r[idx["订单号"]]).strip(),
            "channel": to_dec(r[idx["渠道金额"]]),
            "book": to_dec(r[idx["账务金额"]]),
            "note": str(r[idx["差异说明"]] or "").strip() if "差异说明" in idx else "",
        })
    return out


def judge(row: dict) -> dict:
    """单笔差异 → 结论 + 依据 + 置信度。"""
    t = row["type"]
    res = {"action": "", "rule": "", "conf": "high", "why": ""}

    if t == "金额不符":
        ch, bk = row["channel"], row["book"]
        if ch is None or bk is None:
            res.update(action="金额缺失，无法判定，转人工核对", rule="R08", conf="low")
        else:
            diff = abs(bk - ch)
            res["why"] = f"差额 {diff} 元"
            if diff <= TOLERANCE:
                res["action"] = "自动平账，不登记差异台账"
            else:
                res["action"] = "转人工复核，台账记录处理人/处理时间/原因"
            res["rule"] = "R08"
    elif t in FIXED_ACTION:
        res["rule"], res["action"] = FIXED_ACTION[t]
        res["why"] = FIXED_WHY.get(t, "")
    elif t in UNCOVERED_NOTE:
        res["action"] = "规则未覆盖，需人工判断；建议补一条对应处置条款"
        res["why"] = UNCOVERED_NOTE[t]
        res["conf"] = "uncovered"
    else:
        res["action"] = "未知差异类型，转人工"
        res["conf"] = "uncovered"
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--xlsx", default=str(DEFAULT_XLSX))
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()

    index = ask.RuleIndex(ask.load_rules(), ask.RULES_PATH)
    diffs = load_diffs(Path(args.xlsx))

    print(f"\n差异报告：{args.xlsx}")
    print(f"规则库：{len(index.rules)} 条    差异 {len(diffs)} 笔\n")

    stat: dict[str, int] = {}
    uncovered: list[str] = []

    for i, row in enumerate(diffs, 1):
        j = judge(row)
        q = TYPE_QUERY.get(row["type"], row["type"])
        hits = index.search(q)
        top = hits[0]
        if args.debug:
            print(f"[检索] {row['type']} -> " + " | ".join(f"{h['no']}={h['score']}" for h in hits),
                  file=sys.stderr)

        # 交叉校验：判定引用的条款必须在检索召回集合内，否则降级为未覆盖
        recalled = {h["no"] for h in hits}
        if j["rule"] and j["rule"] not in recalled:
            j["conf"] = "uncovered"
            j["action"] += "（依据条款未进召回，需人工确认）"

        tag = {"high": "确定", "low": "存疑", "uncovered": "未覆盖"}[j["conf"]]
        stat[tag] = stat.get(tag, 0) + 1
        if j["conf"] == "uncovered":
            uncovered.append(row["type"])

        print("=" * 68)
        print(f"[{i}] {row['order']}    {row['type']}    [{tag}]")
        ch = "—" if row["channel"] is None else f"{row['channel']}"
        bk = "—" if row["book"] is None else f"{row['book']}"
        print(f"    渠道 {ch}    账务 {bk}")
        if j["why"]:
            print(f"    情况：{j['why']}")
        print(f"    处置：{j['action']}")
        if j["conf"] != "uncovered" and j["rule"]:
            r = next((x for x in index.rules if x["no"] == j["rule"]), None)
            if r:
                print(f"    依据：{r['no']} {r['title']}")
        elif j["conf"] == "uncovered":
            print(f"    最接近：{top['no']} {top['title']}（{top['score']} 分，仅供参考，不构成依据）")

    print("=" * 68)
    print(f"\n汇总：共 {len(diffs)} 笔 —— " + "、".join(f"{k} {v} 笔" for k, v in stat.items()))
    if uncovered:
        from collections import Counter

        print("知识缺口：" + "、".join(f"{k}×{v}" for k, v in Counter(uncovered).items())
              + " → 建议补条款后重跑 verify.py")
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
