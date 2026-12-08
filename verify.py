"""一键验收：检索命中 / 拒答边界 / 引用白名单 / 答案完整性。

不依赖模型，纯检索层验证，1 秒内跑完。交付前跑这一条命令即可：
    python verify.py            # 默认走抽取式回答，校验引用合法性
    python verify.py -v         # 打印每题 top3 明细
    python verify.py --llm      # 命中题走真模型，验生成层（需 Ollama，较慢）

退出码：0 全过；1 有失败。
"""

from __future__ import annotations

import argparse
import re
import sys
import urllib.request

import ask

# (问题, 期望条款号)；期望条款号为 None 表示「规则中未覆盖」，必须拒答
CASES: list[tuple[str, str | None]] = [
    ("应付金额以哪个字段为准？", "R01"),
    ("计价顺序是怎样的，先算单品还是整单？", "R02"),
    ("满减门槛怎么判断，会不会用到会员等级？", "R03"),
    ("多个整单活动同时命中怎么办？", "R04"),
    ("同一个商品两条减钱规则怎么叠加？", "R05"),
    ("用卡券的订单应付金额怎么算？", "R06"),
    ("消费后积分怎么算？", "R07"),
    ("余额抵扣后怎么知道还要付多少现金？", "R08"),
    ("充值单参与活动吗？", "R09"),
    ("草稿单多久失效？", "R10"),
    ("活动什么条件下生效？", "R11"),
    ("退货的单子参加活动吗？", "R12"),
    ("退款 8000 元谁审批？", "R13"),
    ("没付款的订单能申请退款吗？", "R14"),
    ("重复提交退款会退两次钱吗？", "R15"),
    ("前端传过来的价格直接用吗？", "R16"),
    ("折扣活动的折扣比例怎么算？", "R17"),
    ("积分不够还能抵扣吗？", "R18"),
    ("充值赠送的金额怎么算？", "R19"),
    ("积分门槛活动怎么判断能不能参加？", "R20"),
    ("会员等级怎么决定折扣率？", "R21"),
    ("订单成交金额和原价怎么区分？", "R22"),
    ("售后单有哪些状态，驳回了还能再申请吗？", "R23"),
    ("退款金额能超过订单金额吗？", "R24"),
    ("售后撤回时余额不足怎么办？", "R25"),
    ("售后退款走哪个账户记账？", "R26"),
    ("配送单的运费什么时候扣减？", "R27"),
    ("商品没上架能下单吗？", "R28"),
    ("行小计怎么算，活动拆行怎么处理？", "R29"),
    ("结算前多次改价以哪次为准？", "R30"),
    ("订单级优惠怎么分摊到商品行？", "R31"),
    ("满减和折扣互斥时怎么选？", "R32"),
    ("会员折扣在促销之前还是之后算？", "R33"),
    ("优惠券什么时候抵扣，能抵运费吗？", "R34"),
    ("包邮门槛按什么金额判断？", "R35"),
    ("税费怎么计算？", "R36"),
    ("第二件半价怎么算？", "R37"),
    ("无理由退货时效是几天？", "R38"),
    ("退款审核和到账要多久？", "R39"),
    ("组合商品怎么拆分计价？", "R40"),
    ("门店专属活动能在别的门店用吗？", "R41"),
    ("同一个活动每人最多能参加几次？", "R42"),
    ("活动的优先级怎么定，谁先执行？", "R43"),
    ("活动改了以后，三个月前的单据金额会变吗？", "R44"),
    ("超时没付款的单子会自动关闭吗？", "R45"),
    ("下单会占用库存吗，取消后什么时候释放？", "R46"),
    ("会不会超卖？", "R46"),            # 口语短问，字面只有「超卖」一个词能对上
    ("能只退订单里的其中两件吗？", "R47"),
    ("仅退款和退货退款有什么区别？", "R48"),
    ("退款要原路退回吗，还是可以退到别的渠道？", "R49"),
    ("已经退过一次了还能再退吗，累计能超过实付吗？", "R50"),
    ("积分会过期吗，下单时先冻结还是直接扣？", "R51"),
    ("两个手机号注册的两个会员账号能合并吗？", "R52"),
    ("三本账怎么对账，只核支付状态够吗？", "R53"),
    ("什么时候对账？", "R54"),
    ("多久对一次账？", "R54"),
    ("对账有哪些差异类型？", "R55"),
    ("差几分钱要调账吗？", "R56"),
    ("单边账怎么处理？", "R57"),
    ("跨月的错账怎么改？", "R58"),
    ("特价商品可以参加满减吗？", "R59"),
    ("秒杀商品还能叠加满减吗？", "R59"),
    ("平台券和店铺券能同时用吗？", "R60"),   # 两张不同发券主体的券叠加，区别于 R34（券+满减）
    ("退货时候用户积分和等级怎么处理", "R61"),
    ("这单最后便宜多少钱", "R62"),
    ("退款怎么算", "R63"),
    ("物料的计价口径以什么为准", "R64"),
    ("价格口径是什么", "R64"),
    # opco 库没有的，必须拒答
    ("供应商账期一般是多久？", None),
    ("员工年假有几天？", None),
    ("发票怎么开？", None),
    ("跨境订单的关税怎么算", None),
]

# 分档列举型条款：答案必须包含用户实际适用的那一档，截断答案会漏档（见 README 坑 6）
MUST_CONTAIN: dict[str, str] = {
    "R13": "5000 元以上",   # 分档审批，少任何一档都是错
    "R04": "最低",          # 多活动取最低，答成"取第一个"算错
}


def disp(s: str) -> int:
    """中文按 2 列宽计算，保证终端表格对齐。"""
    return sum(2 if ord(c) > 0x2E80 else 1 for c in s)


def pad(s: str, width: int) -> str:
    return s + " " * max(0, width - disp(s))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--llm", action="store_true",
                    help="命中题走真模型，验生成层（需 Ollama 就绪，较慢）")
    args = ap.parse_args()

    if args.llm:
        try:
            urllib.request.urlopen(f"{ask.OLLAMA_URL}/api/tags", timeout=5)
            print(f"[Ollama] {ask.OLLAMA_URL} 已连通，模型 {ask.MODEL}")
        except Exception as exc:  # noqa: BLE001
            print(f"[FAIL] Ollama 未就绪（{exc}），无法验生成层。"
                  f"先启动 Ollama 并 ollama pull {ask.MODEL}，或用不带 --llm 的检索层验收。")
            return 1

    cases, must = CASES, MUST_CONTAIN
    rules_path = ask.RULES_PATH
    rules = ask.load_rules(rules_path)
    nos = {r["no"] for r in rules}
    # 不写死条数：校验「验收集引用的条款都存在」+「每条规则都有用例」，补 R15 不用改脚本
    phantom = {e for _, e in cases if e} - nos
    if phantom:
        print(f"[FAIL] 验收集引用了不存在的条款：{', '.join(sorted(phantom))}；"
              f"实际规则：{', '.join(sorted(nos))}")
        return 1
    uncovered_rules = nos - {e for _, e in cases if e}
    if uncovered_rules:
        print(f"[FAIL] 这些规则没有对应用例：{', '.join(sorted(uncovered_rules))}（补一条 CASES 再跑）")
        return 1

    index = ask.RuleIndex(rules, rules_path)
    thr = ask.SCORE_THRESHOLD
    rows, fails, paths = [], [], []
    hit_scores, miss_scores, concept_refused = [], [], []

    for q, expect in cases:
        hits = index.search(q)
        top = hits[0]
        score = top["score"]
        recalled = {h["no"] for h in hits}

        if expect is None:
            why = ask.gate_reason(q, hits)   # 与 ask.py 共用判定，避免测试和实现脱节
            ok = why is not None
            tag = "分数低" if why == "score" else ("概念缺失" if why else "")
            got = f"拒答({tag})" if ok else f"误命中 {top['no']}"
            if ok and why == "score":
                miss_scores.append(score)
            elif ok:
                concept_refused.append(score)
        else:
            ok_gate = ask.gate_reason(q, hits) is None
            ok_recall = expect in recalled
            ok = ok_gate and ok_recall
            got = f"{top['no']}" + ("" if ok_recall else f"（{expect} 未进 top{ask.TOP_K}）")
            if ok_gate:
                hit_scores.append(score)

        # 引用白名单：答案的「依据：R0X」必须落在召回集合内
        path = "-"
        if expect is not None and ok:
            res = ask.ask(q, index, offline=not args.llm)
            ans, path = res["answer"], res["source"]
            paths.append(path)
            m = re.search(r"依据：\s*(R\d{2})", ans)
            if not (m and m.group(1) in recalled):
                got += "（引用越界）"
                ok = False
            elif expect not in re.findall(r"R\d{2}", ans):
                got += "（依据未引期望条款）"
                ok = False
            needle = must.get(expect)
            if ok and needle and needle not in ans:
                got += "（答案漏档）"
                ok = False
            # 对外答案不该出现原始表名/字段名或文末附录（正文全用业务术语）
            leak = [k for k in ("附录", "<账单表前缀_>", "<订单表>", "<活动标识字段>", "<特价字段>") if k in ans]
            if ok and leak:
                got += f"（答案泄露原始字段：{leak[0]}）"
                ok = False
            if args.llm:
                if path not in ("llm", "cache"):
                    got += f"（未走模型:{path}）"
                if ans.strip() == ask.REFUSE:
                    got += "（该答却拒答）"
                    ok = False

        if not ok:
            fails.append(q)
        rows.append((q, f"{score:>7.3f}", got, "PASS" if ok else "FAIL", hits))

    w = max(disp(q) for q, *_ in rows) + 2
    print(f"\n阈值 SCORE_THRESHOLD = {thr}    覆盖率 {ask.COVERAGE_THRESHOLD}    "
          f"top_k = {ask.TOP_K}    规则 {len(rules)} 条\n")
    print(f"{pad('问题', w)}{pad('top1分', 10)}{pad('结果', 20)}判定")
    print("-" * (w + 40))
    for q, detail, got, verdict, _ in rows:
        print(f"{pad(q, w)}{detail:<10}{pad(got, 20)}{verdict}")

    if args.verbose:
        print("\n[明细]")
        for q, _, _, _, hits in rows:
            print(f"  {q}  ->  " + " | ".join(f"{h['no']}={h['score']}" for h in hits))

    print("-" * (w + 40))
    print(f"通过 {len(rows) - len(fails)}/{len(rows)}")
    if args.llm and paths:
        from collections import Counter

        stat = "、".join(f"{k}={v}" for k, v in Counter(paths).most_common())
        print(f"生成层路径：{stat}（cache 表示命中缓存，结果同 llm）")
    if hit_scores and miss_scores:
        print(f"分数闸门：命中最低 {min(hit_scores):.3f}   拒答最高 {max(miss_scores):.3f}   "
              f"阈值 {thr}   下沿余量 {thr / max(max(miss_scores), 1e-9):.2f}x")
    if concept_refused:
        print(f"概念闸门：{len(concept_refused)} 笔分数过线但概念缺失（{min(concept_refused):.3f}~"
              f"{max(concept_refused):.3f}），靠覆盖率 {ask.COVERAGE_THRESHOLD} 拦下")

    if fails:
        print("\n[FAIL] " + "；".join(fails))
        return 1
    print("\n[PASS] 检索、拒答、引用三项全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
