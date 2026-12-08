"""业务智能体的「问规则」能力（零额度 / 零依赖版）。

链路：读 rules.md -> 分词 -> BM25 检索 top3 -> 拼 prompt -> Ollama 本地生成 -> 强制带引用。
检索分数低于阈值直接回「规则中未覆盖」，不调模型。

依赖：只用 Python 标准库。装了 jieba 会自动用，不装则退回「中文二元组」分词。

用法：
    python ask.py "退款按什么价格计算？"
    python ask.py --no-llm "退款按什么价格计算？"     # 只看检索
    python ask.py --debug "退款按什么价格计算？"      # 打印检索分数
    python ask.py --check                            # 检查 Ollama 是否就绪
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
RULES_PATH = BASE / "rules.md"
CACHE_PATH = BASE / "cache.json"
UNCOVERED_LOG = BASE / "uncovered.log"
FAQ_PATH = BASE / "faq.md"
FEEDBACK_LOG = BASE / "feedback.log"

# 规则库文件名 → 对外业务名。拒答文案与前端共用这套叫法，避免出现「op/co」这种内部代号
RULESET_LABELS = {
    "rules.md": "业务",
}

OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:3b")
# 生成模型常驻时长。默认 5 分钟太短——业务是「问一句停一会儿再问一句」，
# 每次都要重新加载模型（3b 冷加载实测 ≈9s），是端到端 20s 的主因（B5）。
# -1 表示永久常驻（Ollama 只在显式 keep_alive:0 时才卸载），彻底消除空闲后首请求冷加载。
# 注意：Ollama 要求 -1 传整数（字符串 "-1" 会 400），故默认值用整数 -1；
# 若通过环境变量覆盖，需自行保证是合法时长字符串（如 "15m"）或整数。
OLLAMA_KEEP_ALIVE = os.getenv("OLLAMA_KEEP_ALIVE", -1)
# 向量召回用的 embedding 模型。nomic-embed-text 对中文语义区分差（应命中/应拒答重叠），
# bge-m3（BAAI 多语言）中文效果好，标定出清晰分界（应命中 0.67~0.84 / 应拒答 0.39~0.63）。
EMBED_MODEL = os.getenv("EMBED_MODEL", "bge-m3")
# 向量召回第二路径开关：1 开 0 关。BM25 判拒答时兜底跑语义召回，避免口语问法被字面匹配误拒。
# 需要 Ollama 已 pull EMBED_MODEL（见 README），否则自动静默关闭。
USE_VECTOR_RERANK = os.getenv("USE_VECTOR_RERANK", "1") == "1"
# 向量余弦相似度门槛：问题与规则向量的相似度超过它才改判可答。
# 标定（bge-m3，70 题全量）：真实口语问法 0.71~0.84，超纲拒答题 0.47~0.66，取 0.70 干净分界。
# 注意：向量只在 BM25 判拒答时兜底触发；BM25 已放行的命中题不走这里。
VECTOR_THRESHOLD = float(os.getenv("VECTOR_THRESHOLD", "0.70"))

TOP_K = 3
MAX_TOKENS = 600
TEMPERATURE = 0
# 生成后处理链路的版本号：改了 strip_echo / prune / 依据钉死 这些逻辑就 +1，
# 旧缓存键自动失效。否则改完兜底逻辑，线上仍返回上一版生成的坏答案（靠 manual 清缓存容易忘）。
# v10：新增 FAQ 短路 + 向量召回第二路径，检索层变了，旧缓存答案可能依据错误，故失效。
ANSWER_VERSION = "v11"
# BM25 原始分门槛（非 0-1 相似度），按本机规则实测标定，见 README。
# 边界题会随 rules.md 改动漂移，**以 python verify.py 输出的区间为准**。
SCORE_THRESHOLD = float(os.getenv("SCORE_THRESHOLD", "3.0"))
# 概念覆盖率门槛：问题里的实义汉字有多大比例出现在命中条款里。
# 防的是「分数很高但跑题」——BM25 会静默忽略语料里根本不存在的词，
# 例如「跨境订单的关税怎么算」只靠「跨境订单」命中 R11（退款汇率），「关税」根本没算进去。
COVERAGE_THRESHOLD = float(os.getenv("COVERAGE_THRESHOLD", "0.7"))
REFUSE = "规则中未覆盖"

# 拒答时推荐的示例问题：把「拒绝」变成「引导」。全部经过验证能命中规则、不会拒答，
# 覆盖计价/优惠/券/退款/对账等核心能力面，让新用户拒答后仍有路可走。
SUGGESTED_QUESTIONS = [
    "满减门槛怎么判断",
    "退款多久到账",
    "退款 8000 元谁审批",
    "平台券和店铺券能一起用吗",
    "单边账怎么处理",
    "对账差异超过多少金额需要人工复核",
]

# 覆盖率计算时剔除的功能字/虚词，避免「的、吗、谁、怎么」这类字把覆盖率抬高
STOP_CHARS = set("的了是在和与或按吗呢算怎么什么如何是否可以需要这个那个一下请问我们"
                 "客户订单一般多久谁把被给对从到用做要能会还就都也不没"
                 # 口语问法高频虚词：不补的话，「怎么办/昨天今天/对不上/处理」这类字会撑大
                 # 覆盖率分母，把明明有答案的题（如「昨天和今天的账对不上怎么办」命中 R53）
                 # 误判成概念缺失拒答。
                 "办昨今明天上处理对呢给下中有些这那")

STOP = {"的", "了", "是", "在", "和", "与", "或", "按", "吗", "呢", "怎么", "什么", "如何",
        "是否", "可以", "需要", "这个", "那个", "一下", "请问", "我们", "客户", "订单", "一般", "多久"}

# 分词器开关：默认用中文二元组，**不自动启用 jieba**。
# 实测（jieba 0.42.1，13 条规则）：装了 jieba 反而更差——「退款多久到账？」本该拒答，
# 二元组下 0.775 分（正确拒答），jieba 下涨到 3.751 越过阈值误命中 R10。
# 命中/不命中区间被压到 5.036 / 3.751，只剩 1.15 倍，无法安全标定。
# 需要时显式开：set USE_JIEBA=1
USE_JIEBA = os.getenv("USE_JIEBA", "0") == "1"
try:
    if not USE_JIEBA:
        raise ImportError("USE_JIEBA=0，使用中文二元组")
    import jieba

    jieba.setLogLevel(60)
    _HAS_JIEBA = True
except Exception:  # noqa: BLE001
    _HAS_JIEBA = False

CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
ASCII_WORD = re.compile(r"[a-z0-9]+(?:[._\-][a-z0-9]+)*")

# 口语问法 → 条款用词：BM25 只做字面匹配，「找谁批」跟「审批」一字不沾，
# 不归一化就会把本该命中 R12 的问题判成低分拒答（见 README 坑 16）。
SYNONYMS: list[tuple[str, str]] = [
    ("找谁批", "谁审批"),
    ("找谁审", "谁审批"),
    ("该谁批", "谁审批"),
    ("谁批", "审批"),
    ("要付多少", "应付金额"),
    ("付多少钱", "应付金额"),
    ("付多少", "应付金额"),
    ("多少钱", "金额"),
    ("能退吗", "是否可以退"),
    ("退吗", "是否退"),
    ("算错吗", "是否算错"),
    ("怎样选择", "怎么选"),
    ("怎样选", "怎么选"),
    ("如何选择", "怎么选"),
    # —— 以下为 uncovered-online.log 真实拒答问法反推的扩充条目（2026-11-24）——
    # 替换词必须取自规则库原文用词（R55「差异」、R48「不退货」、R39「到账」），
    # 换成库里没有的说法等于白改，概念闸门照样拦。
    ("同时使用", "同时用"),
    ("一起使用", "同时用"),
    ("一起用", "同时用"),
    ("对不上", "有差异"),        # 「账对不上」→「账有差异」，对齐 R55 差异类条款
    ("还没发货", "不退货"),      # 「货还没发」问的是仅退款，R48 用词是「不退货」
    ("货还没发", "不退货"),
    ("退回来", "退回"),          # 「积分怎么退回来」→ R49/R61 的「退回」
    ("退钱", "退款"),
    ("多长时间", "多久"),
    ("多久能到账", "多久到账"),
    ("多久才会到账", "多久到账"),
]

# 带正则的归一化（SYNONYMS 处理不了的模式）。数字+量词是典型：
# 「退款8000块」里的「块」规则库里一个都没有，必须折成「元」。
SYNONYM_REGEX: list[tuple[str, str]] = [
    (r"(\d)\s*块(?!钱)", r"\1元"),
]


def normalize_query(text: str) -> str:
    """把口语问法折成条款用词，只改问句不改规则库。"""
    for slang, formal in SYNONYMS:
        text = text.replace(slang, formal)
    for pat, repl in SYNONYM_REGEX:
        text = re.sub(pat, repl, text)
    return text


# —— FAQ 高频问法短路 ——
# 线上 uncovered.log 挖出的真实问法，BM25 要么打 0 分、要么命中错规则（如「平台券和店铺券
# 能同时用吗」被 R04/R34 误命中，正解是 R60）。FAQ 把问法精确钉到规则号，命中后跳过
# BM25 分数闸门，直接把该规则当 top1 走正常生成链路（仍强制带依据、仍做概念闸门与完整性校验）。
# 只映射「问法→规则号」，不存标准答案：答案仍由检索到的规则原文生成，避免维护一份会过期的死答案。
def _faq_norm(text: str) -> str:
    """问法归一化：去标点/空白，供 FAQ 精确匹配。不做同义词替换，保持与 faq.md 左列一致。"""
    return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", text)


def load_faq(path: Path = FAQ_PATH) -> dict[str, str]:
    """读 faq.md：每行「问法 = R编号」，归一化后建 dict。文件不存在则返回空表（不报错）。"""
    faq: dict[str, str] = {}
    if not path.exists():
        return faq
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith(">"):
            continue
        if "=" not in line:
            continue
        left, right = line.split("=", 1)
        key, val = _faq_norm(left), right.strip().upper()
        if key and re.fullmatch(r"R\d{2}", val):
            faq[key] = val
    return faq


def faq_hit(question: str, faq: dict[str, str]) -> str | None:
    """问题命中 FAQ 返回规则号，否则 None。优先精确匹配，再退化为包含匹配（子串）。"""
    q = _faq_norm(question)
    if not q:
        return None
    if q in faq:
        return faq[q]
    # 退化：FAQ 左列是问题子串（用户加了「请问」「帮我看看」等前后缀时仍能命中）
    for key, no in faq.items():
        if len(key) >= 4 and key in q:
            return no
    return None



def tokenize(text: str) -> list[str]:
    text = text.lower()
    if _HAS_JIEBA:
        toks = [t.strip() for t in jieba.lcut_for_search(text)]
    else:
        toks = ASCII_WORD.findall(text)
        for run in CJK_RUN.findall(text):
            toks.extend(run[i : i + 2] for i in range(len(run) - 1))
            if len(run) == 1:
                toks.append(run)
    return [t for t in toks if t and t not in STOP and not re.fullmatch(r"[\W_]+", t)]


def load_rules(path: Path = RULES_PATH) -> list[dict]:
    """按「## R编号 标题」切条款：一条规则一个 chunk，保证语义不被切断。"""
    rules, cur = [], None
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^##\s+(R\d{2})\s+(.+?)\s*$", line)
        if m:
            if cur:
                rules.append(cur)
            cur = {"no": m.group(1), "title": m.group(2), "body": []}
        elif line.startswith("#"):
            # 非条款标题（如文末「## 附录」）一律结束当前条款。
            # 以前只跳过标题行本身，附录表格的每一行都被当成上一条规则的正文，
            # 于是最后一条规则的 text 里混进整张字段对照表，一命中就把表带进答案。
            # 注意要先收尾再清空：最后一条规则后面紧跟附录时，清空 cur 会把这条规则丢掉。
            if cur:
                rules.append(cur)
            cur = None
        elif cur is not None and line.strip():
            cur["body"].append(line.strip())
    if cur:
        rules.append(cur)
    for r in rules:
        r["text"] = "\n".join(r["body"])
    return [r for r in rules if r["text"]]


class BM25:
    """标准 BM25（k1=1.5, b=0.75），约 20 行，省掉一个依赖。"""

    def __init__(self, docs: list[list[str]], k1: float = 1.5, b: float = 0.75):
        self.tfs = [Counter(d) for d in docs]
        self.lens = [len(d) for d in docs]
        self.avg = sum(self.lens) / max(len(self.lens), 1)
        self.k1, self.b = k1, b
        df: Counter = Counter()
        for tf in self.tfs:
            df.update(tf.keys())
        n = max(len(docs), 1)
        self.idf = {t: math.log(1 + (n - d + 0.5) / (d + 0.5)) for t, d in df.items()}

    def scores(self, query: list[str]) -> list[float]:
        out = []
        for tf, dl in zip(self.tfs, self.lens):
            s = 0.0
            for t in query:
                f = tf.get(t, 0)
                if f:
                    s += self.idf.get(t, 0.0) * f * (self.k1 + 1) / (
                        f + self.k1 * (1 - self.b + self.b * dl / max(self.avg, 1e-9))
                    )
            out.append(s)
        return out


class RuleIndex:
    def __init__(self, rules: list[dict], source: str | Path = ""):
        self.rules = rules
        self.bm25 = BM25([tokenize(f"{r['title']} {r['text']}") for r in rules])
        # 规则库身份：拒答文案要说清「你问的这条不在哪个库里」，不能写死 rules.md
        self.source = Path(source).name if source else "规则库"
        self.label = RULESET_LABELS.get(self.source, "业务")
        # 规则库指纹：缓存键要带上它，否则换库后同一个问题会命中上一个库的答案
        # （demo 的「退款 8000 元谁审批」是 R12，opco 里是 R13，串库就答错引用）
        blob = "\n".join(f"{r['no']}|{r['title']}|{r['text']}" for r in rules)
        self.fingerprint = hashlib.sha1(blob.encode("utf-8")).hexdigest()[:12]
        # 向量索引惰性初始化：首次拒答时才 build，避免启动即 63 次 embedding 拖慢服务
        self._vector: VectorIndex | None = None

    def search(self, question: str, k: int = TOP_K) -> list[dict]:
        raw = self.bm25.scores(tokenize(normalize_query(question)))
        order = sorted(range(len(raw)), key=lambda i: -raw[i])[:k]
        return [{**self.rules[i], "score": round(raw[i], 3)} for i in order]

    def rule_by_no(self, no: str) -> dict | None:
        """按规则号取一条规则，供 FAQ 短路把正确规则钉成 top1。"""
        for r in self.rules:
            if r["no"] == no:
                return r
        return None


def _embed(text: str) -> list[float] | None:
    """调 Ollama /api/embeddings 拿向量。任何失败返回 None，由调用方静默降级。"""
    try:
        data = _post(
            "/api/embeddings",
            {"model": EMBED_MODEL, "prompt": text, "keep_alive": OLLAMA_KEEP_ALIVE},
            timeout=60,  # 模型冷启动（从磁盘加载 1.2GB bge-m3）可能超过 30s
        )
        return data.get("embedding")
    except (urllib.error.URLError, OSError, KeyError, json.JSONDecodeError):
        return None


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class VectorIndex:
    """向量召回第二路径：BM25 判拒答时兜底做语义召回。

    只针对「口语问法用词与规则文档不重合、但意思相同」的场景（BM25 打 0 分）。
    规则向量惰性构建（首次拒答才 build，避免启动时 63 次 embedding 请求拖慢服务）；
    embedding 模型冷启动超时是暂时的，故失败后允许重试（带时间退避），不用永久禁用。
    """

    def __init__(self, rules: list[dict]):
        self.rules = rules
        self._vecs: list[list[float]] | None = None
        self._retry_at = 0.0  # 上次失败时间戳，失败后 60s 内不再重试，避免冷启动期反复空跑

    def _ensure(self) -> bool:
        if self._vecs is not None:
            return True
        import time as _t
        if _t.time() < self._retry_at:
            return False
        vecs = []
        for r in self.rules:
            v = _embed(f"{r['title']} {r['text']}")
            if v is None:
                self._retry_at = _t.time() + 60
                print("[warn] embedding 模型暂不可用，60s 后重试向量召回", file=sys.stderr)
                return False
            vecs.append(v)
        self._vecs = vecs
        return True

    def search(self, question: str) -> tuple[dict, float] | None:
        """返回 (最相似规则, 相似度)；不可用或无结果返回 None。"""
        if not USE_VECTOR_RERANK:
            return None
        if not self._ensure():
            return None
        qv = _embed(question)
        if qv is None:
            return None
        best_i, best_s = -1, -1.0
        for i, v in enumerate(self._vecs):
            s = _cosine(qv, v)
            if s > best_s:
                best_i, best_s = i, s
        if best_i < 0:
            return None
        return self.rules[best_i], best_s


def build_prompt(question: str, hits: list[dict]) -> str:
    ctx = "\n\n".join(f"【{i}】{h['no']} {h['title']}\n{h['text']}" for i, h in enumerate(hits, 1))
    return f"""你是电商财务对账助手。只能依据下面【规则】回答，不得使用常识补充，不得编造条款号。

【规则】
{ctx}

【问题】{question}

输出要求：
1. 用规则原文的措辞作答，可以简化句式，但不得省略适用条件；
2. 被引条款里的每一项结论都要答到：分档、列举的必须逐档完整列出；一句条款里有多个结论（例如「怎么退」+「现金怎么算」+「积分怎么扣回」）就分句写全，不能只答其中一句；
3. 规则原文没有算式时不要自己编计算，更不要把金额相除；
4. 最后单独一行写「依据：R0X」，只写实际依据的编号，多个用顿号分隔；
5. 规则无法回答时，只输出「{REFUSE}」，不要解释；
6. 问题简短、口语化（如「会不会超卖」「能叠加吗」）不等于规则无法回答：只要【规则】里有对应条款，就必须据实作答，不要因为问法简短就误判为「无法回答」。"""


def _post(path: str, payload: dict, timeout: int = 180) -> dict:
    req = urllib.request.Request(
        f"{OLLAMA_URL}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def ask_ollama(prompt: str) -> str:
    data = _post(
        "/api/generate",
        {
            "model": MODEL,
            "prompt": prompt,
            "stream": False,
            # 常驻：不加这个，模型空闲 5 分钟就被卸载，下次提问要重新加载
            # （线上实测 3b 冷加载 ≈9s，是 B5「端到端 20s」的主因）
            "keep_alive": OLLAMA_KEEP_ALIVE,
            "options": {"temperature": TEMPERATURE, "num_predict": MAX_TOKENS},
        },
    )
    return data["response"].strip()


def ask_ollama_stream(prompt: str):
    """流式生成：逐块 yield 文本增量，供 SSE 首字快速返回。

    与 ask_ollama 同一套采样参数，只是 stream=True。生成的原始文本仍是「草稿」，
    调用方必须再走一遍 _clean_answer 做引用校正/幻觉句裁剪，以校订版为最终答案。
    """
    payload = {
        "model": MODEL,
        "prompt": prompt,
        "stream": True,
        "keep_alive": OLLAMA_KEEP_ALIVE,
        "options": {"temperature": TEMPERATURE, "num_predict": MAX_TOKENS},
    }
    req = urllib.request.Request(
        f"{OLLAMA_URL}/api/generate",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        for line in resp:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line.decode("utf-8"))
            except json.JSONDecodeError:
                continue
            piece = obj.get("response") or ""
            if piece:
                yield piece
            if obj.get("done"):
                break


def check_ollama() -> None:
    try:
        raw = urllib.request.urlopen(f"{OLLAMA_URL}/api/tags", timeout=5).read().decode("utf-8")
        tags = json.loads(raw)
        names = [m["name"] for m in tags.get("models", [])]
        print(f"Ollama 已就绪：{OLLAMA_URL}")
        print(f"本地模型：{', '.join(names) if names else '（空，先执行 ollama pull ' + MODEL + '）'}")
        print(f"目标模型：{MODEL} -> {'已安装' if any(n.startswith(MODEL.split(':')[0]) for n in names) else '未安装'}")
    except Exception as exc:  # noqa: BLE001
        print(f"连不上 Ollama（{exc}）\n请确认已安装并运行：https://ollama.com/download")


def fix_citation(answer: str, hits: list[dict]) -> str:
    """引用校验：编号必须在召回集合内，否则回填 top1，防止编造条款。"""
    allowed = {h["no"] for h in hits}
    cited = re.findall(r"R\d{2}", answer)
    bad = [c for c in cited if c not in allowed]
    if bad or not cited:
        top = hits[0]
        body = re.sub(r"\n?依据[:：].*$", "", answer, flags=re.S).strip()
        note = f"（原引用 {','.join(bad)} 不在召回结果中，已回填）" if bad else ""
        return f"{body}\n\n依据：{top['no']}{note}"
    # 小模型常把「依据」写在最前，统一挪到最后一行
    lines = [ln for ln in answer.splitlines() if not re.match(r"^\s*依据[:：]", ln)]
    cite_lines = [ln for ln in answer.splitlines() if re.match(r"^\s*依据[:：]", ln)]
    body = "\n".join(lines).strip()
    if not cite_lines:
        return answer
    # 依据行本身也要校验：模型会写「R0X」「依据：R2」这类不存在的编号
    tail = cite_lines[-1].strip()
    tail_codes = re.findall(r"R\d{2}", tail)
    good = [c for c in tail_codes if c in allowed]
    if not good:
        return f"{body}\n\n依据：{hits[0]['no']}（原依据行「{tail}」无有效编号，已回填）"
    if good != tail_codes or len(tail_codes) > len(set(tail_codes)):
        return f"{body}\n\n依据：{'、'.join(dict.fromkeys(good))}"
    return f"{body}\n\n{tail}"


def _norm(s: str) -> str:
    """去掉标点空白，用于判断"模型是不是把问题抄成了标题"。"""
    return re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", s)


def strip_echo(question: str, answer: str) -> str:
    """小模型爱把问题原样抄在答案第一行当标题，去掉它（只删与问题等价的行）。"""
    lines = answer.splitlines()
    qn = _norm(question)
    while lines:
        first = _norm(lines[0])
        if not first:
            lines.pop(0)
            continue
        if first == qn or (len(first) > 6 and (qn in first or first in qn)):
            lines.pop(0)
            continue
        break
    return "\n".join(lines).lstrip("\n")


def strip_dup_lead(answer: str) -> str:
    """模型常先给一句总结、再抄条款原文，两句意思一样，读起来像结巴。

    「特价商品默认不参与满减。特价商品默认不参加满减：特价、秒杀价……」——
    前一句是后一句的压缩版。只删首句，且要求两句二元组重合 ≥0.6，
    保证真正的补充信息（数字、例外）不会被误删。
    """
    parts = [p for p in re.split(r"(?<=[。！？])", answer, maxsplit=1)]
    if len(parts) < 2:
        return answer
    head, rest = parts[0].strip(), parts[1].lstrip()
    if not rest or len(head) > 40:
        return answer
    hg, rg = _bigrams(head), _bigrams(rest[:120])
    if hg and rg and len(hg & rg) / len(hg) >= 0.6:
        return rest
    return answer


def _tier_amounts(text: str) -> list[str]:
    """条款里出现的金额档位（去重保序），用于检查模型是否漏档。"""
    seen: list[str] = []
    for m in re.finditer(r"(\d[\d,]*(?:\.\d+)?)\s*(万?元)", text):
        token = f"{m.group(1).replace(',', '')}{m.group(2)}"
        if token not in seen:
            seen.append(token)
    return seen


def load_cache() -> dict:
    if CACHE_PATH.exists():
        try:
            return json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def extractive_answer(hits: list[dict]) -> str:
    """无模型时的降级回答：整条摘录最相关条款 + 依据，天然不会幻觉。

    不截取前 N 句：分档列举型条款（审批权限、运费按发货状态分情况）一旦截断，
    就会漏掉用户实际适用的那一档，等于答错。规则本身只有 2-3 句，整条返回最稳。
    """
    top = hits[0]
    body = " ".join(s.strip() for s in top["text"].splitlines() if s.strip())
    return f"{body}\n\n依据：{top['no']}"


def _log_uncovered(question: str, top: dict) -> None:
    """把规则外问题记到 uncovered.log，用于发现知识缺口。按行追加，不覆盖。"""
    try:
        with UNCOVERED_LOG.open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}\t{question}\t{top['no']}={top['score']}\n")
    except OSError:
        pass  # 日志写不进不影响主流程


# 用户反馈类型 → 中文标签（前后端共用一套叫法）
FEEDBACK_KINDS = {
    "good": "有帮助",
    "bad": "没帮助",
    "wrong": "答案错了",
}


def log_feedback(question: str, answer: str, kind: str, note: str = "",
                 refs: list | None = None, source: str = "") -> None:
    """把用户对答案的评价记到 feedback.log，作为真实错例的收集入口。

    按行追加（和 uncovered.log 同样的形态），一行一条 JSON，
    便于后续 grep / 批量导入规则库。

    这里记录的是**用户认为有问题的答案**，价值在于拿到「哪条规则被问出来时答不对」
    这种带上下文的真实样本——uncovered.log 只记「答不出来」的，答错的那些才是
    规则本身写得不够准的信号。
    """
    if kind not in FEEDBACK_KINDS:
        kind = "bad"
    try:
        with FEEDBACK_LOG.open("a", encoding="utf-8") as f:
            # refs 既可能是编号字符串（前端传 ["R01"]），也可能是条款 dict（内部调用传
            # [{"no": "R01"}]）——两种都归一成编号字符串，别让调用方踩坑。
            ref_nos = []
            for r in (refs or []):
                if isinstance(r, dict):
                    no = str(r.get("no", "") or "")
                else:
                    no = str(r or "")
                if no:
                    ref_nos.append(no)
            rec = {
                "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "kind": kind,
                "kind_label": FEEDBACK_KINDS[kind],
                "question": (question or "")[:200],
                "answer": (answer or "")[:500],
                "note": (note or "")[:300],
                "refs": ref_nos[:5],
                "source": source or "",
            }
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001
        print(f"[feedback] 写 feedback.log 失败：{type(exc).__name__}: {exc}")


def char_coverage(question: str, rule: dict) -> tuple[float, str]:
    """问题里的实义汉字有多大比例出现在条款（标题+正文）中；返回 (覆盖率, 缺失字)。

    BM25 对语料里不存在的词完全不扣分，「关税」这种词会被静默忽略，
    于是「跨境订单的关税怎么算」靠「跨境订单」就能拿高分。这层只看字符在不在场，
    专门抓「分数高但概念全缺」的跑题命中。

    为什么不用 2-gram / 分词：二元组会切出「境订」「单关」这类永远匹配不上的垃圾 gram，
    把分母撑大——实测命中区间压到 0.30~0.80、不命中 0.00~0.29，两个区间重叠，无阈值可用。
    字符级实测 0.77~1.00 / 0.00~0.67，能干净分开。见 README 坑 10。
    """
    chars = {c for c in question if "\u4e00" <= c <= "\u9fff" and c not in STOP_CHARS}
    if not chars:
        return 1.0, ""
    absent = chars - set(rule["title"] + rule["text"])
    # 按问题里的出现顺序输出缺失字：sorted() 按码位排，会把「员工年假」显示成「假年工员」
    missing = "".join(dict.fromkeys(c for c in question if c in absent))
    return 1 - len(absent) / len(chars), missing


def gate_reason(question: str, hits: list[dict]) -> str | None:
    """None 表示可以答；否则返回拒答原因。ask 与 verify 共用同一套判定，避免测试与实现脱节。"""
    top = hits[0]
    if top["score"] < SCORE_THRESHOLD:
        return "score"
    cov, missing = char_coverage(normalize_query(question), top)
    if cov < COVERAGE_THRESHOLD:
        return f"concept:{missing}"
    return None


def refuse_hint(hits: list[dict], total: int, why: str = "score",
                source: str = "rules.md", label: str = "对账/退款") -> str:
    """拒答时说明边界和下一步，别只丢一句「未覆盖」。

    source / label 由调用方按当前规则库传入，不能写死——门店营销库拒答时
    却告诉用户「仅 rules.md 中的 14 条对账规则」，等于答非所问。"""
    top = hits[0]
    if why.startswith("concept:"):
        missing = why.split(":", 1)[1]
        reason = (f"  原因：虽然命中 {top['no']} {top['title']}（{top['score']} 分），但问题里的"
                  f"「{missing}」在 {total} 条规则中完全没有出现。\n"
                  f"  命中的条款只覆盖了问题的修饰部分，直接套用会答非所问，故拒答。\n")
    elif top["score"] <= 0:
        reason = "  最接近：没有任何条款与之相关（相关度 0，问题与规则库无交集）。\n"
    else:
        reason = (f"  最接近：{top['no']} {top['title']}（相关度 {top['score']} < 阈值 "
                  f"{SCORE_THRESHOLD}，仅供参考，不构成答案）\n")
    return (
        f"  覆盖范围：仅 {source} 中的 {total} 条{label}规则，此问题不在范围内（不是程序出错）。\n"
        + reason
        + f"  如需支持：把规则按「## R编号 标题」格式补进 {source}（接着现有最大编号往下排），"
        "再跑 python verify.py 重新标定阈值。\n"
        "  该问题已记入 uncovered.log。"
    )


def _sentences(text: str) -> list[str]:
    """按中文句读切句，用于逐句检查模型有没有漏掉适用条件。"""
    parts = re.split(r"[。；\n]+", text)
    return [p.strip() for p in parts if len(p.strip()) >= 6]


def _bigrams(text: str) -> set[str]:
    """只保留中英文数字，切二元组；标点不计入，避免「，。的」把覆盖率虚高。"""
    s = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", text)
    return {s[i:i + 2] for i in range(len(s) - 1)} or {s}


def answer_matches_top(answer: str, top: dict, threshold: float = 0.4) -> bool:
    """答案主体是否真的在讲召回第一条（而不是 top3 里另一条）。

    小模型拿到 3 条候选时，会挑「读起来最像总述」的那条作答，于是出现
    「召回第一条是 R42，答案却是 R02 的内容、依据也写 R02」——引用合法、
    验收照样过，用户拿到的是别的条款。这里用二元组覆盖率判归属，
    低于阈值就降级为条款原文，宁啰嗦不串条。"""
    body = re.sub(r"依据[:：].*$", "", answer)
    grams = _bigrams(body)
    if not grams:
        return False
    return len(grams & _bigrams(top["text"])) / len(grams) >= threshold


def echoes_question(question: str, answer: str, limit: int = 1) -> bool:
    """答案是否在复述问题本身。

    实测「差几分钱要调账吗」的答案长这样：
        分档：
        - 单品活动：差几分钱要调账吗？
        - 整单活动：差几分钱要调账吗？

    小模型见惯了分档条款，会硬套「档位：问题」的句式，等于把问题抄两遍当答案。
    strip_echo 只处理首行，这里管整篇：问题原文（去标点）出现超过 limit 次即判复述。"""
    qn = _norm(question)
    if len(qn) < 5:
        return False
    return _norm(answer).count(qn) > limit


def prune_foreign_sentences(answer: str, top: dict, others: list[dict]) -> str:
    """删掉模型从其它候选条款抄来的整句。

    实测「能只退其中两件吗」的答案里混进了 R32（满减互斥）和 R53（三本账对账）
    的原文句子——主体是对的，但用户会读到两句完全无关的规定，以为也有依据。
    双条件才删：与本条重合度 < 0.3 **且** 与某条候选重合度 ≥ 0.6（确系抄自别条），
    模型自己组织的总结句通常与本条重合度高，不会被误删。"""
    cite = ""
    m = re.search(r"依据[:：][^\n]*", answer)
    if m:
        cite = m.group(0)
        answer = answer.replace(cite, "")
    top_grams = _bigrams(top["text"])
    other_grams = [_bigrams(h["text"]) for h in others]
    kept: list[str] = []
    for piece in re.split(r"(?<=[。；！？\n])", answer):
        s = piece.strip()
        if len(s) < 8:
            kept.append(piece)
            continue
        grams = _bigrams(s)
        cover_top = len(grams & top_grams) / len(grams)
        cover_other = max((len(grams & g) / len(grams) for g in other_grams), default=0.0)
        if cover_top < 0.3 and cover_other >= 0.6:
            continue
        kept.append(piece)
    body = re.sub(r"\n{3,}", "\n\n", "".join(kept)).strip()
    return f"{body}\n\n{cite}" if cite else body


def incomplete_clauses(answer: str, hits: list[dict]) -> list[str]:
    """找出被引用条款里模型没覆盖到的句子。

    1.5B 这类小模型最爱把多句条款概括成一句，引用却是合法的，
    于是「条款号对、结论漏了」。这里按句做**二元组**覆盖检查，漏了就补原文。

    为什么不用单字覆盖：标点和常用字会把覆盖率抬到 0.5 以上。
    实测 R07 第三句「退款成功后，原发放的消费积分按退款比例扣回」
    在模型完全没答的情况下单字覆盖率仍有 0.53，二元组只有 0.27。"""
    ans_grams = _bigrams(answer)
    # 只补首条：模型常顺手引一条无关编号（问 R21 却写「依据：R07」），若按引用补原文，
    # 会把一段无关条款塞进答案。多条款场景少补一段原文无害，串条款误导用户才是硬伤。
    cited_hits = hits[:1]
    ans_nums = {m.group(1).replace(",", "") for m in re.finditer(r"(\d[\d,]*)", answer)}
    missing: list[str] = []
    for h in cited_hits:
        # 金额档位必须逐个出现：少了任何一档就是漏档
        for tier in _tier_amounts(h["text"]):
            num = re.match(r"\d+", tier).group(0)
            if num not in ans_nums:
                missing.append(f"{h['no']}｜金额档 {tier} 未提及")
        for sent in _sentences(h["text"]):
            grams = _bigrams(sent)
            if not grams:
                continue
            cover = len(grams & ans_grams) / len(grams)
            if cover < 0.5:
                missing.append(f"{h['no']}｜{sent}|{cover:.2f}")
    return missing


def ensure_complete(answer: str, hits: list[dict]) -> tuple[str, list[str]]:
    """模型漏档时，把被引条款的原文附在答案后面，保证不丢适用条件。"""
    missing = incomplete_clauses(answer, hits)
    if not missing:
        return answer, []
    # 只附真正漏句的条款，不按答案里出现的编号附——否则会把乱引的无关条款带进来
    nos = {m.split("｜")[0] for m in missing}
    blocks = [h for h in hits if h["no"] in nos] or hits[:1]
    body = re.sub(r"\n?依据[:：].*$", "", answer, flags=re.S).strip()
    # 答案本身就是条款全文照抄时，再附一遍原文只是把同一段话印两遍
    def _cover(t: str) -> float:
        bg, tg = _bigrams(body), _bigrams(t)
        return len(bg & tg) / len(tg) if tg else 0.0
    blocks = [h for h in blocks if _cover(h["text"]) < 0.85]
    if not blocks:
        return answer, []
    quote = "\n\n".join(f"【原文】{h['no']} {h['title']}\n{h['text']}" for h in blocks)
    cite_line = re.search(r"依据[:：].*$", answer)
    tail = f"\n\n依据：{cite_line.group(0).split('：', 1)[-1].strip()}" if cite_line else ""
    return f"{body}\n\n{quote}{tail}", missing


# 系统元问题：问「你是什么 / 有哪些规则 / 答错怎么办」，与业务规则无关，不走检索也不进 uncovered.log。
# 直接在入口短路，省一次模型调用，也避免把「你是什么」误记成知识缺口。
META_INTRO = (
    "我是门店业务智能体，能查数据（库存/物料/订单）、按规则答业务问题、还能帮你下销售单（需人工审批）。\n"
    "规则问答部分基于 BM25 检索 + 本地大模型，回答必须附条款依据、答不上就拒答。\n"
    "当前规则库：{label}（{count} 条），覆盖 {label} 场景的计价、优惠、退款、售后、对账等规则。\n"
    "你可以直接问业务问题，例如「满减门槛怎么判断」「0.18裸铜库存多少」「帮 C001 下 200kg 单」。"
)

META_PATTERNS = [
    (r"你(是|为)?(什么|啥|谁|个什么)(系统|东西|玩意|工具)?", "intro"),
    (r"(有哪些|有什么|列出|都有哪些|现有|都有什么).{0,4}(规则|条款|内容)", "intro"),
    (r"(能回答|会回答|可以回答|支持).{0,4}(什么|哪些|啥)", "intro"),
    (r"(答错|回答错误|回答错).{0,4}(怎么办|怎么处理|如何处理)", "err"),
]

META_ERR_REPLY = (
    "本系统只依据规则库回答，且每条回答强制附带条款依据；检索分数不够或概念不匹配时会拒答（宁可不答也不错编）。\n"
    "如果你发现回答与规则不符，把问题反馈给维护者，补进规则库或调整阈值即可。"
)


def meta_reply(question: str, index: RuleIndex) -> dict | None:
    """命中系统元问题时直接返回自我介绍，None 表示不是元问题。"""
    q = question.strip()
    if len(q) > 20:  # 元问题都是短句，超长的一律当业务问题
        return None
    for pat, kind in META_PATTERNS:
        if re.search(pat, q):
            if kind == "err":
                return {"question": question, "answer": META_ERR_REPLY, "hits": [],
                        "source": "meta", "hint": ""}
            return {"question": question,
                    "answer": META_INTRO.format(label=index.label, count=len(index.rules)),
                    "hits": [], "source": "meta", "hint": ""}
    return None


def _retrieve(question: str, index: RuleIndex, debug: bool = False) -> tuple[list[dict], str | None]:
    """检索 + 双闸门：返回 (hits, why)。why 非空表示应拒答。

    从 ask() 抽出来，让同步与流式两条链路共用同一套检索/拒答判定，
    避免流式版本另写一份召回逻辑导致两边答案不一致。
    """
    # FAQ 短路：高频口语问法精确钉到规则号，跳过 BM25 分数闸门（这些问法 BM25 常打 0 分
    # 或命中错规则）。命中后仍走正常生成链路：概念闸门、强制带依据、完整性校验一个不少。
    faq = load_faq()
    faq_no = faq_hit(question, faq)
    hits = index.search(question)
    faq_pinned = False
    if faq_no:
        rule = index.rule_by_no(faq_no)
        if rule is not None:
            if not hits or hits[0]["no"] != faq_no:
                # 把 FAQ 规则钉成 top1：score 给一个确保过闸的高分，其余照常 BM25 召回
                others = [h for h in hits if h["no"] != faq_no][: TOP_K - 1]
                hits = [dict(rule, score=max(rule.get("_none", 0), SCORE_THRESHOLD + 1.0), _faq=True)] + others
            # 钉定状态与 top1 是否恰好已是目标规则无关。曾只在「top1 不是目标规则」时
            # 才标记 pinned，于是「不想要了货还没发钱怎么退」漏网：BM25 本来就把 R48
            # 排到 top1（5.171 分过分数闸），但概念闸门看到问题里的「想」「钱」不在
            # R48 正文里照样拒答——FAQ 确认过的映射被字面启发式翻案，评估集实测抓出。
            faq_pinned = True
    if debug:
        src = " | ".join(f"{h['no']}={h['score']}" for h in hits)
        print(f"[检索] {src}{'  (FAQ 钉定)' if faq_pinned else ''}", file=sys.stderr)

    # 拒答优先：先判断能不能答，再决定要不要花钱/调模型
    # FAQ 钉定的规则是人工核对过的强映射，跳过概念闸门（char_coverage 是拦 BM25 误命中的
    # 字面启发式，会对「不想要了货还没发钱怎么退→R48」这种已确认映射误拦，覆盖仅 0.40）。
    if faq_pinned:
        # 只保留 score 闸门（钉定时已抬高，必过），跳过 char_coverage
        why = "score" if hits[0]["score"] < SCORE_THRESHOLD else None
    else:
        why = gate_reason(question, hits)
    if why:
        # 向量召回第二路径：BM25 判拒答时，用语义向量兜底捞回「用词不同但意思相同」的规则。
        # 只有向量相似度足够高才改判可答，否则维持拒答（宁缺毋滥，防止向量把不相关规则硬塞进来）。
        if index._vector is None:
            index._vector = VectorIndex(index.rules)
        vr = index._vector.search(question)
        if vr is not None:
            vrule, vsim = vr
            if vsim >= VECTOR_THRESHOLD:
                others = [h for h in hits if h["no"] != vrule["no"]][: TOP_K - 1]
                hits = [dict(vrule, score=max(hits[0]["score"], SCORE_THRESHOLD + 1.0), _vector=True)] + others
                if debug:
                    print(f"[向量] BM25 拒答，向量召回 {vrule['no']}={vsim:.3f} 已改判可答", file=sys.stderr)
                # 向量相似度本身即是语义匹配的证明（阈值 0.70 已把「跨境关税 0.663」这类
                # 超纲题拦在外）。不再叠字面覆盖率复查：char_coverage 是为 BM25 设计的字面
                # 启发式，会对「积分下单就扣还是收货才扣→R51」这种语义正确但用词不同的问法误拦。
                why = None  # 放行，走正常生成链路
            elif debug:
                print(f"[向量] BM25 拒答，向量最高 {vrule['no']}={vsim:.3f} 低于阈值 {VECTOR_THRESHOLD}，维持拒答", file=sys.stderr)
    return hits, why


def _clean_answer(question: str, raw_answer: str, hits: list[dict]) -> str:
    """生成后处理：引用校正 → 幻觉句裁剪 → 依据钉死 → 完整性兜底。

    抽成函数是为了让「流式草稿」和「同步答案」走完全相同的校订链路——
    流式只是把原始 token 先给人看，最终以本函数的结果为准。
    """
    answer = strip_dup_lead(strip_echo(question, fix_citation(raw_answer, hits)))
    # 能走到这里说明检索层已放行（gate_reason=None），此时模型若仍输出「规则中未覆盖」，
    # 属于小模型对口语短问/是非问的保守误拒（如 3b 对「会不会超卖」），或「答对之后画蛇添足
    # 补一句未覆盖」（如 3b 对「退货积分等级」）。统一把独立的「规则中未覆盖」句子剥掉：
    #   剥掉后正文为空 → 纯误拒，降级为抽取式回答；
    #   剥掉后正文仍有实质内容 → 说明前面其实答对了，去掉那句多余的「未覆盖」即可。
    body_no_refuse = re.sub(
        # 线上实测（qwen2.5:1.5b）模型会把「规则中未覆盖」写在句子中间（「…双签。规则中
        # 未覆盖\n【原文】…」），原来的 (^|\n) 锚点只抓行首写法，中间写法漏网。这里去掉
        # 锚点：llm 分支里任何位置的「规则中未覆盖」都是多余的拒答文案，剥完后正文为空
        # 才是纯误拒（降级为抽取式），有正文就只去掉这句。
        r"规则中未覆盖\s*(?=[。；\n【]|$)", "", answer
    ).strip()
    if not body_no_refuse or not re.sub(r"\n?依据[:：].*$", "", body_no_refuse, flags=re.S).strip():
        print("[warn] 检索已命中但模型只输出拒答文案，降级为抽取式回答", file=sys.stderr)
        answer = extractive_answer(hits)
        missing = []
    else:
        if body_no_refuse != answer:
            print("[warn] 模型答案中夹带「规则中未覆盖」已剥离", file=sys.stderr)
        answer = body_no_refuse
        answer, missing = ensure_complete(answer, hits)
    if missing:
        print(f"[warn] 模型输出漏掉 {len(missing)} 处适用条件，已附条款原文", file=sys.stderr)
    answer = prune_foreign_sentences(answer, hits[0], hits[1:])
    # 依据行钉死在召回第一条：模型常把顺带引用的编号写成依据（问 R21 写「依据：R07」），
    # 用户会以为答案是那条规定的。条款号一律以检索结果为准，不信模型自报。
    m = re.search(r"依据[:：]\s*((?:R\d{2}[、,，\s]*)+)", answer)
    if not m or not m.group(1).strip().startswith(hits[0]["no"]):
        answer = re.sub(r"\n?依据[:：][^\n]*", "", answer).rstrip()
        answer = f"{answer}\n\n依据：{hits[0]['no']}"
    # 模型串了条款（答的是 top3 里另一条）时，用条款原文兜底
    if not answer_matches_top(answer, hits[0]) or echoes_question(question, answer):
        print("[warn] 答案偏离首条规则或在复述问题，已降级为条款原文", file=sys.stderr)
        answer = extractive_answer(hits)
    return answer


def _cache_key(question: str, index: RuleIndex) -> str:
    return hashlib.sha1(
        f"{MODEL}|{ANSWER_VERSION}|{index.fingerprint}:{question}".encode("utf-8")).hexdigest()


def ask(question: str, index: RuleIndex, debug: bool = False, no_llm: bool = False,
        offline: bool = False) -> dict:
    meta = meta_reply(question, index)
    if meta is not None:
        return meta

    hits, why = _retrieve(question, index, debug)
    if why:
        _log_uncovered(question, hits[0])
        return {"question": question, "answer": REFUSE, "hits": hits, "source": "gate",
                "hint": refuse_hint(hits, len(index.rules), why, index.source, index.label),
                "suggestions": SUGGESTED_QUESTIONS}
    if no_llm:
        return {"question": question, "answer": "", "hits": hits, "source": "none"}
    if offline:
        return {"question": question, "answer": extractive_answer(hits), "hits": hits, "source": "extractive"}

    key = _cache_key(question, index)
    cache = load_cache()
    if key in cache:
        return {**cache[key], "hits": hits, "source": "cache"}

    try:
        raw_answer = ask_ollama(build_prompt(question, hits))
        answer = _clean_answer(question, raw_answer, hits)
    except (urllib.error.URLError, OSError, KeyError, json.JSONDecodeError) as exc:
        print(f"[warn] 模型未就绪（{exc}），本次降级为抽取式回答", file=sys.stderr)
        return {"question": question, "answer": extractive_answer(hits), "hits": hits,
                "source": "extractive"}
    record = {"question": question, "answer": answer, "citations": re.findall(r"R\d{2}", answer)}
    cache[key] = record
    CACHE_PATH.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    return {**record, "hits": hits, "source": "llm"}


def ask_stream(question: str, index: RuleIndex, debug: bool = False):
    """流式问答：yield 事件字典 {event, data}，供 webapp 包成 SSE。

    事件序列：
      stage(retrieving)  立刻发，前端马上有反馈（首字响应 < 3s 靠它兜住）
      stage(retrieved)   召回/闸门结束，带上命中的条款，前端可以先渲染依据
      delta              Ollama 逐块吐出的**草稿**正文
      final              校订版完整响应（含 answer/refs/source）。前端用它替换草稿，
                         因为引用校正、幻觉句裁剪、依据钉死都在这一步完成。
    拒答与缓存命中只发 final，不产生 delta。
    """
    meta = meta_reply(question, index)
    if meta is not None:
        yield {"event": "final", "data": {"_meta": meta}}
        return

    yield {"event": "stage", "data": {"stage": "retrieving", "text": "正在检索规则库…"}}
    hits, why = _retrieve(question, index, debug)
    refs = [{"no": h["no"], "title": h["title"], "score": round(h["score"], 3),
             "text": h.get("text", "")} for h in hits]

    if why:
        _log_uncovered(question, hits[0])
        yield {"event": "final", "data": {"source": "gate", "refs": refs,
                                          "answer": REFUSE,
                                          "hint": refuse_hint(hits, len(index.rules), why,
                                                              index.source, index.label),
                                          "suggestions": SUGGESTED_QUESTIONS,
                                          "draft": False}}
        return

    key = _cache_key(question, index)
    cache = load_cache()
    if key in cache:
        yield {"event": "final", "data": {"source": "cache", "answer": cache[key]["answer"],
                                          "refs": refs, "draft": False}}
        return

    yield {"event": "stage",
           "data": {"stage": "generating", "refs": refs,
                    "text": f"已命中 {hits[0]['no']} {hits[0]['title']}，正在生成答案…"}}
    acc: list[str] = []
    try:
        for piece in ask_ollama_stream(build_prompt(question, hits)):
            acc.append(piece)
            yield {"event": "delta", "data": {"text": piece}}
    except (urllib.error.URLError, OSError, KeyError, json.JSONDecodeError) as exc:
        print(f"[warn] 流式生成失败（{exc}），降级为抽取式回答", file=sys.stderr)
        yield {"event": "final", "data": {"source": "extractive", "refs": refs,
                                          "answer": extractive_answer(hits), "draft": False}}
        return

    answer = _clean_answer(question, "".join(acc), hits)
    record = {"question": question, "answer": answer, "citations": re.findall(r"R\d{2}", answer)}
    cache[key] = record
    CACHE_PATH.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    yield {"event": "final", "data": {"source": "llm", "answer": answer, "refs": refs,
                                      "draft": True}}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("question", nargs="*")
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--offline", action="store_true", help="不调模型，用抽取式回答")
    ap.add_argument("--rules", default=str(RULES_PATH),
                    help="规则库文件路径（默认 rules.md）")
    args = ap.parse_args()

    if args.check:
        check_ollama()
        return

    rules_path = Path(args.rules)
    if not rules_path.exists():
        sys.exit(f"规则库不存在：{rules_path}")
    index = RuleIndex(load_rules(rules_path), rules_path)
    if not args.question and not args.no_llm:
        print("未给问题，跑验收 5 问（第 4 问故意超纲，验证会不会拒答）\n")

    questions = [" ".join(args.question)] if args.question else [
        "退款按什么价格计算？",
        "整单退款时优惠券退不退？",
        "已经发货的订单退款，运费退吗？",
        "员工年假有几天？",
        "对账发现 0.5 元的差异，需要人工复核吗？",
    ]
    for q in questions:
        r = ask(q, index, debug=args.debug, no_llm=args.no_llm, offline=args.offline)
        print("=" * 60)
        print(f"问：{q}")
        print("-" * 60)
        if args.no_llm:
            for h in r["hits"]:
                print(f"  {h['no']}  score={h['score']:<7} {h['title']}")
        else:
            print(r["answer"] or REFUSE)
            if r.get("hint"):
                print(r["hint"])
            print(f"[路径] {r['source']}")


if __name__ == "__main__":
    main()
