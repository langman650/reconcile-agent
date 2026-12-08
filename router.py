"""意图分诊员：把「用户问的是查数据、还是问规则」的判定从前端挪到后端。

两级判定：
  1. 关键词白名单（零成本、确定性）——命中即定，绝不调模型；
  2. 命中不了再让本地 qwen 模型做一次四选一分类（inventory / order / rules / unknown）。

返回路由结果 route ∈ {query, rules, propose, fallback}：
  - query    → 走 data_query 查真实业务数据（库存/物料/历史订单）
  - rules    → 走 ask.py 规则问答
  - propose  → 走 ops_store 生成写操作提案（销售下单），人工审批才落库
  - fallback → 判定不了，兜底走问答，并在响应里附推荐问法

判定结果同时给出「归因」（keyword / model / model_timeout / model_unavailable /
model_unknown / default），方便日志与排查——归因必须如实，不能把模型超时伪装成 default。
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent

# 复用 ask.py 的 Ollama 地址与模型名，避免两处配置漂移
try:
    import ask  # noqa: F401
    OLLAMA_URL = ask.OLLAMA_URL
    MODEL = ask.MODEL
except Exception:  # noqa: BLE001  独立跑 router 时退回落脚点默认值
    OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
    MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:3b")

# 分类兜底开关：False 时跳过模型分类，未命中白名单一律 fallback（省一次模型调用）
USE_MODEL_CLASSIFY = os.getenv("USE_MODEL_CLASSIFY", "1") == "1"
# 分类用哪个模型：默认与问答同模型（线上实测 3b 对「还能接新单吗」判 order，
# 1.5b 误判成 rules，故不为一秒延迟牺牲准确率）。
ROUTE_MODEL = os.getenv("ROUTE_MODEL", MODEL)
# 模型分类超时（秒）。线上实测：3b 模型热态一次分类 0.2s，冷启动加载需 9s——
# 原先写死 2s，冷启动必然超时 → 模型这一级等于从来没生效（B1 根因）。
# 因此把「常驻」当第一手段（KEEP_ALIVE + 启动预热），超时放宽到 5s 兜住极少数冷调用。
CLASSIFY_TIMEOUT = float(os.getenv("ROUTE_CLASSIFY_TIMEOUT", "5"))
# 分类模型常驻时长：空闲超过这个时间 Ollama 才卸载模型。常驻后单次分类 ~0.2s。
# -1 表示永久常驻，彻底消除空闲后首请求冷加载（1.5b 冷加载约 2.5s）。
# 注意：Ollama 要求 -1 传整数（字符串 "-1" 会 400），故默认值用整数 -1。
CLASSIFY_KEEP_ALIVE = os.getenv("ROUTE_CLASSIFY_KEEP_ALIVE", -1)

# ---------------------------------------------------------------- 关键词白名单
# 数据查询类关键词：从原前端 doAsk 的正则白名单迁来，并扩充了同义说法。
# 匹配优先级：order 类（单价/历史订单）先于 inventory 类（库存/结存），因为
# 「C001 上次单价多少」同时含「单价」和隐含的订单场景，须归 order。
QUERY_KEYWORDS = {
    "inventory": [
        "库存", "结存", "有没有货", "有货吗", "还有多少", "剩多少", "缺货", "备货",
        "裸铜", "棵铜", "物料", "货有多少", "在库", "现货",
    ],
    "order": [
        "单价", "历史订单", "上次", "上次多少钱", "最近订单", "成交价", "多少钱一公斤",
        "多少钱", "价格", "这单", "那单", "发货", "发到哪", "物流", "到哪了", "寄出",
        "承运",
    ],
}

# 订单号强特征：2~4 个大写字母 + 8 位以上数字（如 XF2611020002、C00126101901）。
# 命中即判 order，确定性优先，不依赖模型。注意与客户号 C001（[A-Z]\d{3}）区分：订单号数字段更长。
ORDER_NO_RE = re.compile(r"[A-Z]{2,4}\d{8,}")

# 规则问答类关键词：命中即明确判 rules，即使句子里也混了「库存」之类的中性词。
RULES_KEYWORDS = [
    "满减", "折扣", "优惠券", "券", "积分", "退款", "退货", "售后", "对账", "差异",
    "账期", "审批", "门槛", "叠加", "抵扣", "运费", "包邮", "秒杀", "特价", "会员",
    "开票", "发票", "税费", "税率", "结算", "单边账", "挂账", "核销", "超卖", "限购",
    "改价", "价保", "补差", "返现", "佣金", "分账", "平账", "冲销", "凭证",
    # 「口径」「计价」是规则问答强信号：价格口径 / 计价口径 / 金额口径 / 实付口径
    # 都对应规则条款（R22/R62/R63），不能因句子里同时混了「裸铜」「价格」就误判为查数据。
    # 注意：一旦句子里点名了具体物料（见 PRICE_MODE_MATERIAL_RE），就属于「答案在账套里」
    # 而非「答案在规则里」，由 classify_by_keyword 先行判成 material 查询（B3）。
    "口径", "计价",
    # 「规定/规则/条款/交期」是问规则语义的提问词：即使句子里混了「发货/物流」这类
    # 也会出现在 order 关键词里的中性词（如「交期或发货的规定有哪些」），也必须判 rules，
    # 不能因「发货」二字被 order 抢走（评测集用例 09 的误判根因）。
    # 注意：「发货」本身不进这里——「这单发到哪了」是查订单物流，仍走 order。
    "交期", "规定", "规则", "条款",
]

# 「具体物料 + 口径/计价」= 查物料主数据（price_mode 字段），不是查规则（B3）。
# 典型：「裸铜线的价格口径是什么」——63 条规则里没有裸铜线条款，答案在 material.price_mode。
# 物料指认方式三选一：0.15裸铜 这类规格名、裸铜线/裸铜 这类品名、8 位物料编码。
MATERIAL_REF_RE = re.compile(r"0\.\d+\s*裸铜|裸铜|(?<![A-Za-z0-9])\d{8}(?!\d)")
PRICE_MODE_WORDS = ("口径", "计价", "怎么计价", "加工费")

# 写操作提案类关键词：命中即判 propose，把「下单/订货/采购」这类指令转成一次 propose_write 提案。
# 判定优先级须在 query 之前、rules 之后（下单指令不能因句子里混了「单价」就被 order 抢走）。
PROPOSE_KEYWORDS = [
    "下单", "订货", "采购", "订购", "订一批", "买一批", "帮我下", "帮我订", "帮我买",
    "下个单", "下一单", "来一批", "来一车", "要一批",
]

# 下单动作正则：动词（下/订/买/采/来/要）+ 中间可夹物料名等 + 数量 + 单位。
# 覆盖「帮C001下200kg单」「订200公斤」「订 0.15裸铜线 200kg」这类口语化下单指令。
# 关键：中间段用「非中文句读」字符类，但必须保留英文句点「.」——
# 物料名「0.15裸铜线」里的「.」若被排除，正则就跨不过它去匹配后面的「200kg」。
# 数量用纯整数 \d+ 且必须紧跟重量单位，这样「0.15」小数不会被误当数量。
PROPOSE_ACTION_RE = re.compile(
    r"(?:下|订|买|采|采购|下单|订货)\s*[^，。；;!！?？]{0,20}?\s*"
    r"(\d+)\s*(kg|公斤|千克|吨|斤|批|车|单|箱|件|卷|盘)"
)


def _norm(text: str) -> str:
    """只做「棵铜→裸铜」这类用户常见错字容错，不改变其它字符。"""
    return (text or "").strip().replace("棵铜", "裸铜")


def classify_by_keyword(text: str) -> str | None:
    """关键词白名单第一级判定。命中返回 inventory/order/rules/propose/material，否则 None。

    优先级：material(物料+口径) > rules > propose > 订单号 > order > inventory。
    - material 最先：句子里点名了具体物料又问口径/计价，答案在 material.price_mode 里，
      把它判 rules 会让双闸门拒答（B3 的根因）；
    - rules 次之（「满减」「退款」这类规则词无可争议）；
    - propose 再次之（「订/下 + 数量」是强下单指令，须抢在订单号之前——否则
      「按历史订单 XF2611020002 单价下单」里的订单号会被误判成「查这单」，
      其实它是下单依据）；
    - 订单号再其次（直接报 XF2611020002 且没有下单动作 → 查这单）；
    - order 先于 inventory（「C001 上次单价多少」须归 order）。
    """
    t = _norm(text)
    # 具体物料 + 口径 → 查物料主数据（price_mode），不是问规则
    if any(w in t for w in PRICE_MODE_WORDS) and MATERIAL_REF_RE.search(t):
        return "material"
    if any(k in t for k in RULES_KEYWORDS):
        return "rules"
    # 下单指令：关键词命中，或「动词+数量+单位」动作模式命中（覆盖「帮C001下200kg单」这类）
    if any(k in t for k in PROPOSE_KEYWORDS) or PROPOSE_ACTION_RE.search(t):
        return "propose"
    if ORDER_NO_RE.search(t):            # 直接报订单号（无下单动作），确定性最高
        return "order"
    if any(k in t for k in QUERY_KEYWORDS["order"]):
        return "order"
    if any(k in t for k in QUERY_KEYWORDS["inventory"]):
        return "inventory"
    return None


def _structured_guess(text: str) -> str | None:
    """模型不可用时的确定性降级网（只在模型超时/未安装时启用）。

    只认最强特征——客户号/订单号/8 位物料编码——命中就按数据查询处理。
    这样 Ollama 挂掉或模型没装时，路由不会整体退化成「一律问答拒答」，
    但也不会抢走模型正常工作时该由模型判定的口语化问法（B1 的 reason 仍是 model）。
    """
    t = _norm(text)
    if ORDER_NO_RE.search(t):
        return "order"
    if re.search(r"(?<![A-Z])([A-Z]\d{3})(?!\d)", t) and ("订单" in t or "单" in t):
        return "order"
    if re.search(r"(?<![A-Za-z0-9])\d{8}(?!\d)", t) or "裸铜" in t:
        return "inventory"
    return None


def classify_by_model(text: str) -> tuple[str | None, str]:
    """第二级：本地 qwen 模型四选一分类。

    返回 (label, status)：
      status=ok          label ∈ inventory/order/material/rules/unknown
      status=disabled    USE_MODEL_CLASSIFY=0，本轮压根没调模型
      status=timeout     调用超时（多半是模型冷加载还没完成）
      status=unavailable 连不上 / 模型未安装 / 返回体异常

    区分这三种失败很关键：原实现一律降级成 reason=default，把「模型超时」
    伪装成「没打算调模型」，B1 因此查不出来。
    """
    if not USE_MODEL_CLASSIFY:
        return None, "disabled"
    prompt = (
        "你是电商业务的意图分诊员。判断下面这句话属于哪一类，只输出一个词，"
        "不要解释、不要标点。\n"
        "可选：inventory（查库存/有没有货/能不能接单）、order（查历史订单/单价/价格）、"
        "rules（问优惠/计价/退款等规则）、unknown（都不是或无法判断）。\n\n"
        f"问题：{text}\n"
        "分类："
    )
    payload = {
        "model": ROUTE_MODEL,
        "prompt": prompt,
        "stream": False,
        # 常驻：分类模型被 Ollama 卸载后再调用要重新加载（实测 3b 需 9s，远超超时），
        # 常驻后单次分类只需 0.2s。这是「模型分级路由」能真正生效的前提。
        "keep_alive": CLASSIFY_KEEP_ALIVE,
        "options": {"temperature": 0, "num_predict": 8, "stop": ["\n"]},
    }
    req = urllib.request.Request(
        f"{OLLAMA_URL}/api/generate",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=CLASSIFY_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # 404 = 模型没 pull；500 = 模型加载失败。都属于「模型这一级不可用」
        print(f"[router] 模型分类不可用（HTTP {exc.code}，模型 {ROUTE_MODEL}）", file=sys.stderr)
        return None, "unavailable"
    except (BlockingIOError, TimeoutError) as exc:
        print(f"[router] 模型分类超时（>{CLASSIFY_TIMEOUT:g}s，模型 {ROUTE_MODEL}）：{exc}",
              file=sys.stderr)
        return None, "timeout"
    except urllib.error.URLError as exc:
        # urllib 把 socket 超时也包成 URLError(TimeoutError)
        if isinstance(exc.reason, (TimeoutError, OSError)) and "timed out" in str(exc.reason):
            print(f"[router] 模型分类超时（>{CLASSIFY_TIMEOUT:g}s，模型 {ROUTE_MODEL}）", file=sys.stderr)
            return None, "timeout"
        print(f"[router] 模型分类不可用（{exc}）", file=sys.stderr)
        return None, "unavailable"
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[router] 模型分类不可用（{exc}）", file=sys.stderr)
        return None, "unavailable"
    out = (data.get("response") or "").strip().lower()
    m = re.search(r"\b(inventory|order|material|rules|unknown)\b", out)
    if not m:
        print(f"[router] 模型分类输出无法解析：{out!r}", file=sys.stderr)
        return None, "unavailable"
    return m.group(1), "ok"


def warmup_classifier() -> bool:
    """启动时预热分类模型：把模型拉进内存并置为常驻，让第一次真实提问就能命中模型级。

    不预热的话，服务重启后的头几个问题必然吃 9s 冷加载 → 超时 → 退化成 fallback，
    这正是 B1「实测时模型级从未出现」的另一半原因。
    """
    try:
        payload = {"model": ROUTE_MODEL, "prompt": "分类：", "stream": False,
                   "keep_alive": CLASSIFY_KEEP_ALIVE,
                   "options": {"temperature": 0, "num_predict": 1}}
        req = urllib.request.Request(
            f"{OLLAMA_URL}/api/generate",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=180) as resp:  # 冷加载留足时间
            resp.read()
        print(f"[router] 分类模型已预热并常驻：{ROUTE_MODEL}（keep_alive={CLASSIFY_KEEP_ALIVE}）",
              file=sys.stderr)
        return True
    except Exception as exc:  # noqa: BLE001  预热失败不影响服务，运行时仍会按需调用
        print(f"[router] 分类模型预热失败（{exc}），模型级将按需调用", file=sys.stderr)
        return False


def classify_intent(text: str) -> dict:
    """意图分诊总入口。返回 {route, reason, kind, params}。

    route: query / rules / propose / fallback
    reason（归因，如实标，日志与前端都看它）:
      keyword            关键词/结构化特征命中
      model              模型分类命中
      model_unknown      模型明确判不出（unknown）
      model_timeout      模型调用超时（已按结构化降级网兜一层）
      model_unavailable  模型不可用（未安装/连不上/输出无法解析）
      default            模型级被关闭（USE_MODEL_CLASSIFY=0），直接兜底
    kind:   query 路由下的具体类型 inventory / material / order
    params: query/propose 路由下从问句里抽出的参数
    """
    t = _norm(text)
    kw = classify_by_keyword(t)
    if kw in ("inventory", "order", "material"):
        return {"route": "query", "reason": "keyword", "kind": kw,
                "params": extract_query_params(t, kw)}
    if kw == "rules":
        return {"route": "rules", "reason": "keyword", "kind": None, "params": {}}
    if kw == "propose":
        return {"route": "propose", "reason": "keyword", "kind": None,
                "params": extract_propose_params(t)}

    # 白名单没中 → 模型分类兜底
    model_cls, status = classify_by_model(t)
    if status == "ok" and model_cls in ("inventory", "order", "material"):
        return {"route": "query", "reason": "model", "kind": model_cls,
                "params": extract_query_params(t, model_cls)}
    if status == "ok" and model_cls == "rules":
        return {"route": "rules", "reason": "model", "kind": None, "params": {}}

    # 模型不可用/超时 → 先用确定性降级网救一次（客户号、订单号、物料编码）
    if status in ("timeout", "unavailable"):
        guess = _structured_guess(t)
        if guess:
            print(f"[router] 模型级{status}，结构化降级网判为 {guess}", file=sys.stderr)
            return {"route": "query", "reason": f"model_{status}", "kind": guess,
                    "params": extract_query_params(t, guess)}
        return {"route": "fallback", "reason": f"model_{status}", "kind": None, "params": {}}

    if status == "ok":     # 模型判 unknown
        return {"route": "fallback", "reason": "model_unknown", "kind": None, "params": {}}

    # status == disabled
    return {"route": "fallback", "reason": "default", "kind": None, "params": {}}


def extract_query_params(text: str, kind: str) -> dict:
    """从问句里抽查询参数（与前端 doQuery 原逻辑等价，迁移到后端并补订单号）。"""
    t = _norm(text)
    params: dict = {}

    # 订单号优先：XF2611020002 这类「字母+数字」串，避免被下面的 \d{8} 误当物料编码
    m_order = ORDER_NO_RE.search(t)
    if m_order:
        params["order_no"] = m_order.group(0)

    if kind == "order":
        # 有订单号直接用订单号查；否则退回客户号/物料编码
        if not m_order:
            m_cust = re.search(r"([A-Z]\d{3})", t)  # 客户号，如 C001
            if m_cust:
                params["customer"] = m_cust.group(1)
            m_code = re.search(r"(?<![A-Za-z0-9])(\d{8})(?!\d)", t)  # 物料编码，避开订单号数字段
            if m_code:
                params["material"] = m_code.group(1)
        return params

    # inventory / material：抽 8 位物料编码与「0.xx裸铜」物料名
    m_code = re.search(r"(?<![A-Za-z0-9])(\d{8})(?!\d)", t)  # 8 位物料编码，避开订单号里的数字段
    m_name = re.search(r"0\.\d+\s*裸铜", t)     # 物料名，如 0.15裸铜线
    if not m_name and kind == "material":
        # 「裸铜线的价格口径是什么」只说了品名没说规格 → 用「裸铜」做模糊匹配
        m_name = re.search(r"裸铜(?:线)?", t)
    if m_code:
        params["code"] = m_code.group(1)
    if m_name:
        params["name"] = m_name.group(0).replace(" ", "")
    return params


def extract_propose_params(text: str) -> dict:
    """从下单指令里抽提案参数：客户 / 物料 / 数量 / 单价。

    只做「能从字面确定」的抽取，抽不到就留空，交给 ops_store.propose_order
    的闸门去列缺口（缺什么它最清楚），而不是在这里硬造默认值——护栏的核心
    就是 AI 不能瞎填依据和单价。
    """
    t = _norm(text)
    params: dict = {}

    # 客户号：C001 / XF 开头这类 [A-Z] + 3 位数字（注意避开订单号 XF2611020002 这种长串）
    m_cust = re.search(r"(?<![A-Z])([A-Z]\d{3})(?!\d)", t)
    if m_cust:
        params["customer"] = m_cust.group(1)

    # 物料：优先「0.xx裸铜」名称（更精确、无歧义），其次 8 位编码。
    # 编码用负向断言 (?<![A-Za-z0-9]) 排除「紧跟字母/数字」的情况——
    # 订单号 XF2611020002 里的「26110200」前面紧跟字母 F，不能当物料编码。
    m_name = re.search(r"0\.\d+\s*裸铜", t)
    m_code = re.search(r"(?<![A-Za-z0-9])(\d{8})(?!\d)", t)
    if m_name:
        params["material"] = m_name.group(0).replace(" ", "")
    elif m_code:
        params["material"] = m_code.group(1)

    # 数量：数字 + kg/公斤/吨/斤 单位，或「数字 + 单/批」等
    m_qty = re.search(r"(\d+(?:\.\d+)?)\s*(kg|公斤|千克|吨|斤|单|批|车)", t)
    if m_qty:
        qty = float(m_qty.group(1))
        unit = m_qty.group(2)
        # 吨 → kg 换算；斤 → kg 换算（1 吨=1000kg，1 斤=0.5kg）
        if unit == "吨":
            qty *= 1000
        elif unit == "斤":
            qty *= 0.5
        params["qty_kg"] = qty

    # 单价：显式「@数字」「数字元/kg」「数字 元」这类才抽，其余交给闸门反问
    m_price = re.search(r"(?:@|单价|按)\s*(\d+(?:\.\d+)?)\s*(?:元|块)?(?:/|每)?\s*(?:kg|公斤|千克)?", t)
    if m_price:
        params["unit_price"] = float(m_price.group(1))

    # 依据：用户显式给了「按/参考/依据 + 历史订单/价格」这类说明才抽；
    # 没说的话 basis 留空，闸门会强制要求补（护栏核心：AI 不能替用户编依据）。
    m_basis = re.search(r"(?:按|参考|依据|照|根据)([^，。；;,.!！?？]{4,30})", t)
    if m_basis:
        params["basis"] = "按" + m_basis.group(1).strip()

    return params


def log_route(text: str, decision: dict) -> None:
    """把路由判定结果写进日志（问题原文 + 判定结果 + 命中方式），便于排查误判。

    输出一行结构化日志到 stderr，systemd 会收进 journalctl；本地跑也会落在控制台。
    """
    import time
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = (
        f"[router] {ts} | q={text!r} | route={decision.get('route')} "
        f"| reason={decision.get('reason')} | kind={decision.get('kind')} "
        f"| params={decision.get('params')}"
    )
    print(line, file=sys.stderr)


if __name__ == "__main__":
    # 本地自检：关键词层 + 模型层（模型没起会降级 fallback）
    cases = [
        "81018001 还有货吗",
        "裸铜线的价格口径是什么",
        "今天天气怎么样",
        "XF2611020002 这单发到哪了",
        "0.15裸铜线结存多少",
        "C001 上次单价多少",
        "满减门槛怎么判断",
        "0.18裸铜有货吗",
        "帮 C001 下 200kg 单",
        "帮 C001 订 0.15裸铜线 200kg，按历史订单价",
        "采购 81015001 100公斤",
    ]
    for q in cases:
        r = classify_intent(q)
        log_route(q, r)
        print(f"{q!r:30} -> route={r['route']:8} reason={r['reason']:7} kind={r['kind']} params={r['params']}")
