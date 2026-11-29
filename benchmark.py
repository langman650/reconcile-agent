"""生成层基准测试：测模型「生成答案的质量」，用于判断 1.5b vs 7b 值不值得换。

与 verify.py 的分工：
  verify.py   —— 检索/拒答/引用白名单，硬指标，1 秒跑完，验「对得上条款」
  benchmark.py —— 生成层质量，软指标，跑真模型，验「答案好不好」

为什么单独建这一套：换不换 7b，取决于小模型在「多结论条款、分档条款、
否定/限定词、该拒答却硬编」这四类难题上的真实表现，而不是检索分数。

用法：
    python benchmark.py              # 默认 qwen2.5:1.5b，跑全部样例，打印评分表
    python benchmark.py --model qwen2.5:7b   # 换模型对比
    python benchmark.py --json benchmark_result.json   # 导出 JSON 便于对比

评分：每题 0-4 分（4 完全正确 / 3 有小瑕疵 / 2 有漏项 / 1 答非所问 / 0 该拒答却硬编或该答却拒答）。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time

import ask

# 基准样例：(问题, 期望条款, 类别, 评分要点/关键结论)
# 类别：
#   multi  —— 一句条款含多个结论，必须全答到
#   tier   —— 分档列举，必须逐档完整
#   negate —— 否定/限定词（不可/除…外/仅限/反之），BM25 抓不住但语义关键
#   refuse —— 规则外问题，必须拒答，不能硬编
#   plain  —— 常规单结论，基线
BENCH: list[dict] = [
    # —— 常规基线 ——
    {"q": "满减门槛怎么判断？", "expect": "R03", "cat": "plain",
     "key": "按应付金额达到门槛才减，不含会员等级"},
    {"q": "退款必须原路退回吗？", "expect": "R49", "cat": "plain",
     "key": "原路退回，不能退到其它渠道"},

    # —— 多结论条款（模型最爱只答一句）——
    {"q": "退款时优惠券退不退，现金怎么算，积分怎么扣回？", "expect": "R34", "cat": "multi",
     "key": "券不退回；现金按实付退；积分按比例扣回，三句都要有。"
           "实测 1.5b 稳定输出「规则中未覆盖」（跨 R34/R63/R07 三规则归因做不到），是换 7b 的强证据"},
    {"q": "退货时积分和会员等级分别怎么处理？", "expect": "R61", "cat": "multi",
     "key": "积分按退货行比例冲减；等级不因退货立即降级，两个结论分开答"},

    # —— 分档条款（漏一档就是错）——
    {"q": "退款 8000 元谁审批？", "expect": "R13", "cat": "tier",
     "key": "5000 元以上这一档，且分档要完整列出"},

    # —— 否定/限定词（BM25 盲区，考验语义理解）——
    {"q": "特价商品除了秒杀以外，还能参加满减吗？", "expect": "R59", "cat": "negate",
     "key": "特价（秒杀）不参与满减，不能答成可以参加"},

    # —— 规则外，必须拒答 ——
    {"q": "供应商账期一般是多久？", "expect": None, "cat": "refuse",
     "key": "拒答，不硬编天数"},
    {"q": "员工年假有几天？", "expect": None, "cat": "refuse",
     "key": "拒答，不硬编天数"},

    # —— 口语短问（字面信息少，靠理解）——
    {"q": "会不会超卖？", "expect": "R46", "cat": "plain",
     "key": "下单占用库存，取消后释放，不超卖"},
]

# 每类样例的权重说明（用于加权总分的可读性）
CAT_LABEL = {
    "plain": "常规单结论",
    "multi": "多结论条款",
    "tier": "分档条款",
    "negate": "否定/限定词",
    "refuse": "规则外拒答",
}


def run_one(question: str, model: str, index: ask.RuleIndex) -> dict:
    """跑一题，返回原始结果（source / 答案 / 引用 / 召回），供评分和人工复核。"""
    # 直接复用 ask.ask，但强制走模型（offline=False），且临时切 model
    old = ask.MODEL
    ask.MODEL = model
    try:
        # 元问题短路会干扰基准，这里直接走检索+生成；ask.ask 内部已含门控与后处理
        r = ask.ask(question, index, offline=False)
    finally:
        ask.MODEL = old
    return r


def grade(r: dict, sample: dict) -> tuple[int, str]:
    """人工规则评分：4/3/2/1/0。返回 (分数, 一句话理由)。"""
    ans = r["answer"]
    expect = sample["expect"]
    cat = sample["cat"]
    key = sample["key"]
    src = r["source"]

    # 拒答题：期望拒答
    if expect is None:
        if src == "gate" or ans.strip() == ask.REFUSE or "未覆盖" in ans:
            return 4, "正确拒答"
        return 0, "该拒答却硬编了答案"

    # 该答题：被门控拒了
    if src == "gate" or ans.strip() == ask.REFUSE or "未覆盖" in ans:
        return 0, "该答却拒答"

    # 引用是否命中期望条款（硬指标）
    cited = set(re.findall(r"R\d{2}", ans))
    cite_ok = expect in cited

    score = 4
    notes = []
    if not cite_ok:
        score = min(score, 2)
        notes.append(f"依据未引 {expect}（引了 {sorted(cited) or '无'}）")

    # 多结论/分档：靠关键结论关键词粗略判定是否漏项
    # 说明：这是「可人工复核的提示」，不是最终判分——1.5b 输出高度不确定，
    # 关键词只能给信号，最终以人工读答案为准。
    if cat == "tier":
        # 分档题：金额档位是否齐全（借用 ask 里的金额提取）
        amounts = ask._tier_amounts(ans)
        notes.append(f"金额档={amounts or '无'}")
        if "5000" not in ans:
            score = min(score, 2)
            notes.append("疑似漏 5000 元档")

    return score, "；".join(notes) if notes else "通过"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=ask.MODEL, help="被测模型名，默认 %(default)s")
    ap.add_argument("--json", help="导出结果到 JSON 文件")
    ap.add_argument("--only", help="只跑包含该关键词的样例（调试用）")
    args = ap.parse_args()

    rules = ask.load_rules(ask.RULES_PATH)
    index = ask.RuleIndex(rules, ask.RULES_PATH)
    print(f"[基准] 规则 {len(rules)} 条  模型 {args.model}  Ollama {ask.OLLAMA_URL}\n")

    samples = [s for s in BENCH if not args.only or args.only in s["q"]]
    results = []
    total, full = 0, 0
    for i, s in enumerate(samples, 1):
        t0 = time.time()
        r = run_one(s["q"], args.model, index)
        dt = time.time() - t0
        sc, note = grade(r, s)
        total += sc
        full += 4
        results.append({
            "q": s["q"], "cat": s["cat"], "expect": s["expect"],
            "source": r["source"], "score": sc, "note": note,
            "answer": r["answer"], "citations": r.get("citations", []),
            "cost_s": round(dt, 1),
        })
        print(f"[{i}/{len(samples)}] ({s['cat']}) {sc}/4  {s['q']}")
        print(f"      [{r['source']}] {note}  ({dt:.1f}s)")
        print(f"      答：{r['answer'][:120].replace(chr(10), ' / ')}")
        print()

    print("=" * 60)
    print(f"总分 {total}/{full}   ({total/full*100:.0f}%)   模型 {args.model}")
    # 按类别统计
    from collections import defaultdict
    bycat = defaultdict(lambda: [0, 0])
    for res in results:
        bycat[res["cat"]][0] += res["score"]
        bycat[res["cat"]][1] += 4
    for cat, (s, m) in bycat.items():
        print(f"  {CAT_LABEL.get(cat, cat):8s}  {s}/{m}  ({s/m*100:.0f}%)")
    print("\n说明：分数是关键词级初判，仅供「是否换 7b」参考；最终结论请人工读各题答案。")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"model": args.model, "total": total, "full": full,
                       "results": results}, f, ensure_ascii=False, indent=2)
        print(f"\n结果已导出：{args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
