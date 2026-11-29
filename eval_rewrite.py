"""问题 rewrite 层评估：以 uncovered.log / uncovered-online.log 的真实拒答问法为评估集。

对比两套链路在评估集上的表现：
  裸检索      —— 关掉 normalize_query 同义词归一 + FAQ 钉定（把口语原样丢给 BM25）
  完整 rewrite —— 同义词归一 + 数字单位正则 + FAQ 钉定（线上生产行为）

期望标签三类来源：
  1. faq.md 自动推导（左边问法含在问题里 → 期望命中该规则）
  2. 人工标注超纲题（年假/天气/促销方案设计等，期望拒答——rewrite 不得把它们救活）
  3. 人工标注 meta 题（有哪些规则/你是什么，期望 meta 或拒答）

一票否决项（出现即退出码 1）：
  - 改坏：裸检索命中期望、rewrite 后反而拒答或引错条款
  - 误放行：期望拒答的题被 rewrite 后答上了（防幻觉底线）

用法：python eval_rewrite.py            # 打印逐题对照表 + 汇总
"""
import re
import sys
from pathlib import Path

import ask

BASE = Path(__file__).resolve().parent
LOGS = [BASE / "uncovered-online.log", BASE / "uncovered.log"]

# 人工标注：评估集里不在 faq.md 的题。refuse=期望拒答（超纲），
# meta=期望系统说明或拒答，any=命中任何规则都算过
MANUAL = {
    "帮我设计一个双十一促销方案": "refuse",
    "跨境订单的关税怎么算": "refuse",
    "员工年假有几天": "refuse",
    "年假有几天": "refuse",
    "不参与活动的店铺怎么运营": "refuse",
    "今天北京天气怎么样？适合穿什么衣服？": "refuse",
    "如果回答错误，怎么处理？": "refuse",
    "有多少门店？": "refuse",
    "怎么做营销？": "refuse",
    "有哪些规则？": "meta",
    "你是一个什么系统？": "meta",
    "你这是什么？": "meta",
    "现有对账规则有哪些": "meta",
    "客户取消订单后退款怎么处理？": "any",   # 取消退款走售后，R10/R14/R15 任一命中即可
}

FAQ = ask.load_faq()
# MANUAL 键统一去掉结尾标点，与 load_questions 抽出的问题口径一致
MANUAL = {k.rstrip("？?。！"): v for k, v in MANUAL.items()}


def expected_of(q: str) -> str:
    """优先人工标注，其次 faq.md 推导，最后默认 any。MANUAL 键不带结尾标点。"""
    q_clean = q.strip().rstrip("？?。！")
    if q_clean in MANUAL or q.strip() in MANUAL:
        return MANUAL.get(q_clean) or MANUAL[q.strip()]
    # 与 faq_hit 同一套归一化逻辑，保证推导口径和生产一致
    qn = ask._faq_norm(q)
    for key, no in FAQ.items():
        if len(key) >= 4 and key in qn:
            return no
    return "any"


def load_questions() -> list[str]:
    """从两份拒答日志抽问题去重（保序）。日志格式：时间\t问题\ttop1=Rxx=分数。"""
    seen, qs = set(), []
    for log in LOGS:
        if not log.exists():
            continue
        for line in log.read_text(encoding="utf-8").splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            q = parts[1].strip()
            if q and q not in seen:
                seen.add(q)
                qs.append(q)
    return qs


def status_of(r: dict) -> str:
    """把 ask() 结果折成状态串：meta / 拒答 / 命中的规则号。"""
    src = r.get("source", "")
    if src == "meta":
        return "meta"
    if src == "gate" or not r.get("hits"):
        return "拒答"
    return r["hits"][0]["no"]


def _ok(expected: str, st: str) -> bool:
    """该状态是否满足期望。meta 是系统说明不是业务答案，refuse/meta 互不判错。"""
    if expected == "refuse":
        return st in ("拒答", "meta")
    if expected == "meta":
        return st in ("meta", "拒答")
    if expected == "any":
        return st not in ("拒答", "meta")
    return st == expected


def judge(expected: str, before: str, after: str) -> str:
    """逐题判定 rewrite 带来的变化。"""
    before_ok, after_ok = _ok(expected, before), _ok(expected, after)
    if after_ok and not before_ok:
        return "修复"
    if after_ok and before_ok:
        return "保持"
    if before_ok and not after_ok:
        return "改坏"
    return "未解决"


def run_arm(questions: list[str], index, full: bool) -> dict[str, dict]:
    """跑一遍评估集，返回 {问题: 状态}。full=False 时关掉 rewrite（裸检索）。"""
    if not full:
        ask.normalize_query = lambda t: t     # 关同义词归一
        ask.faq_hit = lambda q, f: None       # 关 FAQ 钉定
    else:
        # 恢复原函数：reload 太重，直接把模块属性绑回去
        import importlib
        spec = importlib.reload(ask)          # 重新加载，恢复被 monkeypatch 的函数
        globals()["ask"] = spec
        # reload 会把「评估拒答不写 uncovered.log」的临时补丁一并恢复，必须重新关上，
        # 否则评估里的超纲题会混进真实用户拒答日志，污染后续 FAQ 挖掘
        spec._log_uncovered = lambda *a, **k: None
    out = {}
    for q in questions:
        try:
            r = ask.ask(q, index, offline=True)
        except Exception as exc:  # noqa: BLE001
            out[q] = f"出错({exc})"
            continue
        out[q] = status_of(r)
    return out


def main() -> int:
    questions = load_questions()
    print(f"评估集：{len(questions)} 个真实问法（来自 uncovered-online.log + uncovered.log）\n")

    # 评估产生的拒答也会写 uncovered.log，污染真实用户数据——临时关掉
    ask._log_uncovered = lambda *a, **k: None

    index = ask.RuleIndex(ask.load_rules(ask.RULES_PATH), ask.RULES_PATH)
    before = run_arm(questions, index, full=False)
    after = run_arm(questions, index, full=True)

    print(f"{'问题':<24} {'期望':<6} {'裸检索':<10} {'rewrite':<10} 判定")
    print("-" * 72)
    counts = {"修复": [], "保持": [], "改坏": [], "未解决": []}
    for q in questions:
        exp = expected_of(q)
        b, a = before.get(q, "?"), after.get(q, "?")
        v = judge(exp, b, a)
        counts.setdefault(v, []).append(q)
        mark = {"改坏": " <<<< 一票否决", "修复": " ++"}.get(v, "")
        print(f"{q:<24} {exp:<6} {b:<10} {a:<10} {v}{mark}")

    fixed, broken = len(counts["修复"]), len(counts["改坏"])
    print("-" * 72)
    refuse_qs = [q for q in questions if expected_of(q) == "refuse"]
    false_pass = [q for q in refuse_qs if after.get(q) not in ("拒答", "meta")]
    base_ok = sum(1 for q in questions if _ok(expected_of(q), before.get(q, "?")))
    after_ok_n = sum(1 for q in questions if _ok(expected_of(q), after.get(q, "?")))
    print(f"裸检索答对 {base_ok}  →  rewrite 后答对 {after_ok_n} / {len(questions)}")
    print(f"修复 {fixed} 题：{', '.join(counts['修复']) or '—'}")
    print(f"改坏 {broken} 题：{', '.join(counts['改坏']) or '—'}")
    print(f"超纲误放行 {len(false_pass)} 题（必须为 0）：{', '.join(false_pass) or '—'}")
    if counts["未解决"]:
        print(f"仍未解决 {len(counts['未解决'])} 题：{', '.join(counts['未解决'])}")

    if broken or false_pass:
        print("\n[FAIL] 存在改坏或超纲误放行，rewrite 层不能上线")
        return 1
    print("\n[PASS] 无改坏、无误放行")
    return 0


if __name__ == "__main__":
    sys.exit(main())
