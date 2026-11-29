"""业务智能体 Web 服务：包一层 HTTP，核心逻辑复用 ask / data_query / ops_store / router"""
import hmac
import json
import os
import re
import secrets
import threading
import time

import ask
import data_query
import ops_store
import router
from pathlib import Path
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

app = FastAPI(title="门店业务智能体")
BASE = Path(__file__).resolve().parent

index = ask.RuleIndex(ask.load_rules(ask.RULES_PATH), ask.RULES_PATH)


def _warmup_vector() -> None:
    """启动后后台预热向量索引，避免第一个拒答问题冷启动时等 10~20s 建索引。"""
    try:
        if ask.USE_VECTOR_RERANK:
            index._vector = ask.VectorIndex(index.rules)
            index._vector._ensure()  # 后台建好，失败也没关系，运行时仍会按需重试
    except Exception:  # noqa: BLE001  预热失败不影响服务
        pass


def _warmup_models() -> None:
    """启动预热两个模型，并让它们常驻内存。

    不预热的话，服务重启 / 模型被卸载后的头几个问题要吃 9s 冷加载：
    分类那一级会直接超时（B1），生成那一级会拖到 20s（B5）。
    """
    router.warmup_classifier()
    try:
        ask.ask_ollama("你好")     # 一句话把生成模型拉进内存，并因 keep_alive 常驻
        print(f"[warmup] 生成模型已预热并常驻：{ask.MODEL}"
              f"（keep_alive={ask.OLLAMA_KEEP_ALIVE}）")
    except Exception as exc:  # noqa: BLE001
        print(f"[warmup] 生成模型预热失败（{exc}），将按需加载")


threading.Thread(target=_warmup_vector, daemon=True).start()
threading.Thread(target=_warmup_models, daemon=True).start()


class Question(BaseModel):
    text: str

class FeedbackReq(BaseModel):
    question: str = ""
    answer: str = ""
    kind: str = "bad"        # good / bad / wrong
    note: str = ""
    refs: list = []
    source: str = ""

class QueryReq(BaseModel):
    kind: str            # inventory / material / order
    code: str = ""
    name: str = ""
    customer: str = ""
    material: str = ""

@app.get("/")
def page():
    return FileResponse(BASE / "index.html")

@app.get("/api/meta")
def api_meta():
    """前端动态读取规则库条数与业务名，条数写死容易和 rules.md 脱节。"""
    return {
        "label": index.label,
        "count": len(index.rules),
        "source": index.source,
    }

@app.post("/api/query")
def api_query(q: QueryReq):
    """查业务数据（只读）：库存 / 物料 / 历史订单。数据源 biz_data.db（样例，未接真实 ERP）。"""
    try:
        r = data_query.query_data(q.kind, code=q.code, name=q.name,
                                  customer=q.customer, material=q.material)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return r

@app.post("/api/ask")
def api_ask(q: Question):
    text = q.text.strip()[:200]          # 限长，防滥用
    if not text:
        raise HTTPException(400, "问题不能为空")
    r = ask.ask(text, index)
    return {
        "question": text,
        "answer": r["answer"] or ask.REFUSE,
        "hint": r.get("hint", ""),
        "source": r["source"],           # llm / cache / extractive / gate / meta
        "suggestions": r.get("suggestions", []),
        "refs": [{"no": h["no"], "title": h["title"], "score": round(h["score"], 3),
                  "text": h.get("text", "")}
                 for h in r["hits"]],
    }


@app.post("/api/feedback")
def api_feedback(f: FeedbackReq):
    """记录用户对答案的评价，作为真实错例的收集入口。

    只写 feedback.log，不改任何业务数据。限长防滥用；写失败也不报错——
    反馈是「尽力而为」的旁路，不该因为它失败而影响用户已经拿到的答案。
    """
    kind = f.kind if f.kind in ask.FEEDBACK_KINDS else "bad"
    try:
        ask.log_feedback(f.question, f.answer, kind, f.note, f.refs, f.source)
    except Exception as exc:  # noqa: BLE001 反馈写失败不影响主流程，但必须留下痕迹
        print(f"[feedback] 写反馈失败：{type(exc).__name__}: {exc}")
    return {"ok": True, "kind": kind, "label": ask.FEEDBACK_KINDS[kind]}


@app.post("/api/route")
def api_route(q: Question):
    """统一入口：后端分诊意图，再分发给查询 / 问答 / 提案 / 兜底。

    响应统一带 route 字段（query / rules / propose / fallback），标实际走了哪条路；
    fallback 复用问答的拒答推荐（suggestions）。前端只调这一个接口。
    """
    text = q.text.strip()[:200]
    if not text:
        raise HTTPException(400, "问题不能为空")

    decision = router.classify_intent(text)
    router.log_route(text, decision)   # 路由判定落日志：问题原文 + route + 命中方式
    return _dispatch(text, decision)


def _dispatch(text: str, decision: dict) -> dict:
    """/api/route 与 /api/route/stream 共用的分发逻辑，保证两条链路返回同样结构。"""
    route = decision["route"]
    reason = decision["reason"]

    if route == "query":
        kind = decision["kind"]
        params = decision["params"]
        try:
            data = data_query.query_data(kind, **params)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return {
            "question": text,
            "route": "query",
            "reason": reason,
            "kind": kind,
            "data": data,
        }

    if route == "propose":
        # 写操作提案：从问句里抽参数 → 过提案闸门。闸门拒绝时如实返回缺口清单
        # （不落操作单），让用户补全后再提案；AI 无审批权，只有人能在网页批准。
        p = decision["params"]
        r = ops_store.propose_order(
            p.get("customer", ""), p.get("material", ""),
            p.get("qty_kg"), p.get("unit_price"),
            # 依据：用户显式说了才用；没说就留空，闸门会强制要求补（护栏核心）
            p.get("basis", ""),
        )
        return {
            "question": text,
            "route": "propose",
            "reason": reason,
            "kind": None,
            "proposal": r,
        }

    # rules 与 fallback 都走问答；fallback 额外在响应里带推荐问法
    r = ask.ask(text, index)
    resp = {
        "question": text,
        "route": "rules" if route == "rules" else "fallback",
        "reason": reason,
        "kind": None,
        "answer": r["answer"] or ask.REFUSE,
        "hint": _hint_with_data_path(text, r),
        "source": r["source"],
        "refs": [{"no": h["no"], "title": h["title"], "score": round(h["score"], 3),
                  "text": h.get("text", "")}
                 for h in r["hits"]],
    }
    if route == "fallback":
        resp["suggestions"] = r.get("suggestions", [])
    return resp


def _hint_with_data_path(text: str, r: dict) -> str:
    """拒答时补一句「这类答案在账套里」，把用户从死胡同引到数据查询（B3 兜底）。

    只在问题点名了具体物料、且确实被闸门拒答时追加——否则会把「问规则」的人误导去查数据。
    """
    hint = r.get("hint", "")
    if r.get("source") != "gate" or not hint:
        return hint
    if re.search(r"裸铜|(?<![A-Za-z0-9])\d{8}(?!\d)", text):
        return hint + ("\n  补充：该物料的计价口径（price_mode）记录在账套物料主数据里，"
                       "问「0.15裸铜线的价格口径是什么」这类句子可直接查数据。")
    return hint


# ---------------------------------------------------------------- 流式（B5）

def _sse(event: str, data: dict) -> str:
    """SSE 帧。ensure_ascii=False：中文直接下发，前端不必再解转义。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _stream_events(text: str):
    """SSE 事件流：第一个 stage 立即下发（首字响应 < 3s），随后 delta 草稿，
    最后一个 final 是校订版完整响应。

    非问答路由（查数据/提案）不涉及模型生成，直接 stage + final 两帧。
    """
    t0 = time.time()
    yield _sse("stage", {"stage": "routing", "text": "正在判断该查数据还是问规则…"})

    decision = router.classify_intent(text)
    router.log_route(text, decision)
    route = decision["route"]

    if route in ("query", "propose"):
        try:
            resp = _dispatch(text, decision)
        except HTTPException as exc:
            yield _sse("final", {"route": route, "error": exc.detail})
            return
        yield _sse("final", {**resp, "draft": False,
                             "elapsed_ms": int((time.time() - t0) * 1000)})
        return

    final_route = "rules" if route == "rules" else "fallback"
    for ev in ask.ask_stream(text, index):
        if ev["event"] != "final":
            yield _sse(ev["event"], ev["data"])
            continue
        d = ev["data"]
        if "_meta" in d:                       # 系统说明类（条数/能力）走 meta 分支
            m = d["_meta"]
            resp = {"answer": m["answer"], "hint": m.get("hint", ""),
                    "source": m["source"], "refs": []}
        else:
            resp = {"answer": d["answer"] or ask.REFUSE, "source": d["source"],
                    "refs": d.get("refs", []), "hint": d.get("hint", "")}
            if final_route == "fallback" and d.get("suggestions"):
                resp["suggestions"] = d["suggestions"]
        yield _sse("final", {"question": text, "route": final_route, "reason": decision["reason"],
                             "kind": None, "draft": d.get("draft", False),
                             "elapsed_ms": int((time.time() - t0) * 1000), **resp})


@app.post("/api/route/stream")
def api_route_stream(q: Question):
    """流式版统一入口（SSE）：前端边收边渲染，避免干等 10s 白屏。"""
    text = q.text.strip()[:200]
    if not text:
        raise HTTPException(400, "问题不能为空")
    return StreamingResponse(
        _stream_events(text),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},  # 关 Nginx 缓冲
    )


# ---------------------------------------------------------------- 写操作审批（仅人工）

# 一次性审批 token：每次拉操作单列表发一个，用一次即作废。
# MCP / AI 没有「发 token」以外的途径拿到有效 token，且 ops 审批工具不在 MCP 工具列表里，
# 双保险确保审批动作只能来自人工浏览器会话（demo 级防护，够用且不引入账号体系）。
_ops_tokens: dict[str, float] = {}
TOKEN_TTL_SECONDS = 600.0

# 运维口令：所有 /api/ops* 接口都要带 X-Ops-Token 头。
# 没有这道关，GET /api/ops 会把一次性 token 发给任何调用者，token 护栏等于形同虚设。
# 未配置 OPS_TOKEN 时一律拒绝（fail closed）——宁可审批面板不可用，也不能让写接口裸奔。
OPS_TOKEN = (os.environ.get("OPS_TOKEN") or "").strip()


def _require_ops_auth(x_ops_token: str = Header(default="")) -> None:
    if not OPS_TOKEN:
        raise HTTPException(503, "写操作接口未启用：服务端未配置 OPS_TOKEN（见 README「写操作鉴权」）")
    # compare_digest：定长比较，避免按字符提前返回泄漏口令长度/前缀
    if not hmac.compare_digest(x_ops_token.strip(), OPS_TOKEN):
        raise HTTPException(401, "运维口令错误")


def _issue_token() -> str:
    import time
    now = time.time()
    for t, exp in list(_ops_tokens.items()):
        if exp < now:
            _ops_tokens.pop(t, None)
    token = secrets.token_urlsafe(24)
    _ops_tokens[token] = now + TOKEN_TTL_SECONDS
    return token


def _consume_token(token: str) -> None:
    if token not in _ops_tokens:
        raise HTTPException(403, "审批 token 无效或已用完（请刷新操作单列表后重试）")
    _ops_tokens.pop(token, None)         # 一次性：用掉即作废


class OpAction(BaseModel):
    op_id: str
    token: str
    reason: str = ""


class ProposalReq(BaseModel):
    op_type: str = "sales_order"
    payload: dict = {}
    basis: str = ""


def _op_view(op: dict) -> dict:
    """操作单给前端看的视图：payload/快照解析成对象。"""
    import json as _json
    return {**{k: op[k] for k in ("op_id", "op_type", "basis", "status",
                                  "created_at", "decided_at", "executed_at", "note")},
            "payload": _json.loads(op["payload"]),
            "before": _json.loads(op["before_image"]),
            "after": _json.loads(op["after_image"])}


@app.get("/api/ops")
def api_ops_list(_auth: None = Depends(_require_ops_auth)):
    """待审批操作单列表 + 一次性审批 token（需运维口令）。"""
    ops_store.init_tables()
    rows = ops_store.list_ops()
    return {"ops": [_op_view(r) for r in rows], "token": _issue_token()}


@app.post("/api/ops")
def api_ops_create(p: ProposalReq):
    """受控提案入口（程序化 / 外部调用）：只产提案，绝不写账套。

    与 /api/route 的写意图分支共用 ops_store.create_proposal —— 同一套闸门：
    op_type 白名单、payload 字段白名单、单价数量硬校验、库存余额校验。
    闸门不过返回 400 + 缺口清单，不会生成任何操作单。
    """
    r = ops_store.create_proposal(p.op_type, p.payload, p.basis)
    if not r["ok"]:
        raise HTTPException(400, r["message"] + (
            "；缺少：" + "；".join(r["missing"]) if r.get("missing") else ""))
    return r


@app.post("/api/ops/approve")
def api_ops_approve(a: OpAction, _auth: None = Depends(_require_ops_auth)):
    _consume_token(a.token)
    r = ops_store.approve(a.op_id)
    if not r["ok"]:
        raise HTTPException(400, r["message"])
    ex = ops_store.execute(a.op_id)      # 批准即原子执行（执行前有快照比对兜底）
    return {**r, "execute": ex}


@app.post("/api/ops/reject")
def api_ops_reject(a: OpAction, _auth: None = Depends(_require_ops_auth)):
    _consume_token(a.token)
    r = ops_store.reject(a.op_id, a.reason)
    if not r["ok"]:
        raise HTTPException(400, r["message"])
    return r


@app.post("/api/ops/rollback")
def api_ops_rollback(a: OpAction, _auth: None = Depends(_require_ops_auth)):
    _consume_token(a.token)
    r = ops_store.rollback(a.op_id)
    if not r["ok"]:
        raise HTTPException(400, r["message"])
    return r
